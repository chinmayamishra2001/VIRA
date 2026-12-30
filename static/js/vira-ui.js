// VIRA web app look & language, shared by every page.
// - Theme (system / light / dark) and colour (accent) from the user's Settings, applied as the page opens.
// - Language: English text on the page is shown in the chosen language using /i18n/<lang>.json. Text without a
//   translation yet is sent to /api/web/i18n (signed-in users) and translated once for everyone.
//   Never translated or sent: anything inside [data-no-i18n] (chats, document names, people's names), scripts, inputs.
// - Settings are kept in this browser (and, in the web app, saved to the user's account) and every open page or
//   in-app window follows changes immediately.
// Use: window.ViraUI.set("lang" | "accent" | "theme" | "layout", value), ViraUI.prefs, ViraUI.LANGUAGES.
(function () {
  "use strict";
  const LANGUAGES = { en: "English", fr: "Français", es: "Español", pt: "Português", ar: "العربية", ha: "Hausa", yo: "Yorùbá", ig: "Igbo",
                      hi: "हिन्दी", bn: "বাংলা", mr: "मराठी", te: "తెలుగు", ta: "தமிழ்", gu: "ગુજરાતી", kn: "ಕನ್ನಡ", ml: "മലയാളം", pa: "ਪੰਜਾਬੀ", ur: "اردو" };
  const ENGLISH_NAMES = { en: "English", fr: "French", es: "Spanish", pt: "Portuguese", ar: "Arabic", ha: "Hausa", yo: "Yoruba", ig: "Igbo",
                         hi: "Hindi", bn: "Bengali", mr: "Marathi", te: "Telugu", ta: "Tamil", gu: "Gujarati", kn: "Kannada", ml: "Malayalam",
                         pa: "Punjabi", ur: "Urdu" };
  // the country flag shown next to each language (simplified drawings, 3:2)
  const star = (cx, cy, r) => Array.from({ length: 10 }, (_, i) => { const a = Math.PI / 5 * i - Math.PI / 2, d = i % 2 ? r * .4 : r; return `${(cx + d * Math.cos(a)).toFixed(2)},${(cy + d * Math.sin(a)).toFixed(2)}`; }).join(" ");
  const bands = (a, b, c, vertical) => vertical
    ? `<rect width="10" height="20" fill="${a}"/><rect x="10" width="10" height="20" fill="${b}"/><rect x="20" width="10" height="20" fill="${c}"/>`
    : `<rect width="30" height="7" fill="${a}"/><rect y="6.6" width="30" height="6.8" fill="${b}"/><rect y="13.3" width="30" height="6.7" fill="${c}"/>`;
  const FLAG_ART = {
    gb: '<rect width="30" height="20" fill="#012169"/><path d="M0,0 30,20M30,0 0,20" stroke="#fff" stroke-width="4"/><path d="M0,0 30,20M30,0 0,20" stroke="#C8102E" stroke-width="1.4"/><path d="M15,0v20M0,10h30" stroke="#fff" stroke-width="6"/><path d="M15,0v20M0,10h30" stroke="#C8102E" stroke-width="3.4"/>',
    fr: bands("#0055A4", "#fff", "#EF4135", true),
    ng: bands("#008751", "#fff", "#008751", true),
    es: '<rect width="30" height="20" fill="#AA151B"/><rect y="5" width="30" height="10" fill="#F1BF00"/>',
    br: '<rect width="30" height="20" fill="#009C3B"/><path d="M15,2.2 27.6,10 15,17.8 2.4,10z" fill="#FFDF00"/><circle cx="15" cy="10" r="4.6" fill="#002776"/><path d="M10.6,9.1q4.6-1.5 8.8,1.7" stroke="#fff" stroke-width=".8" fill="none"/>',
    sa: '<rect width="30" height="20" fill="#006C35"/><path d="M8,6.5h14M9,8.6h12M8.5,10.6h13" stroke="#fff" stroke-width=".9" stroke-linecap="round" stroke-dasharray="2.2 .8"/><path d="M8.5,13.6h12.5" stroke="#fff" stroke-width="1.1" stroke-linecap="round"/><path d="M21,13.6l1.6-.9" stroke="#fff" stroke-width=".8"/>',
    in: bands("#FF9933", "#fff", "#138808", false) + '<circle cx="15" cy="10" r="2.6" fill="none" stroke="#000080" stroke-width=".55"/><circle cx="15" cy="10" r=".55" fill="#000080"/>',
    bd: '<rect width="30" height="20" fill="#006A4E"/><circle cx="13.5" cy="10" r="5.6" fill="#F42A41"/>',
    pk: `<rect width="30" height="20" fill="#01411C"/><rect width="7.5" height="20" fill="#fff"/><circle cx="18.6" cy="10.4" r="5.4" fill="#fff"/><circle cx="20.2" cy="9.1" r="4.8" fill="#01411C"/><polygon points="${star(22.4, 7.2, 1.7)}" fill="#fff"/>`,
  };
  const FLAG_OF = { en: "gb", fr: "fr", es: "es", pt: "br", ar: "sa", ha: "ng", yo: "ng", ig: "ng", hi: "in", bn: "bd", mr: "in",
                    te: "in", ta: "in", gu: "in", kn: "in", ml: "in", pa: "in", ur: "pk" };
  const flag = code => FLAG_ART[FLAG_OF[code]] ? `<svg class="flag" viewBox="0 0 30 20" preserveAspectRatio="none" aria-hidden="true" style="width:21px;height:14px;border-radius:3px;flex:none;box-shadow:0 0 0 1px rgba(0,0,0,.14);vertical-align:-2px">${FLAG_ART[FLAG_OF[code]]}</svg>` : "";
  const RTL = new Set(["ar", "ur"]);
  const DEFAULT_ACCENT = "#5b5bd6";
  const KEYS = { lang: "vira_lang", accent: "vira_accent", theme: "vira_theme", layout: "vira_layout" };
  const root = document.documentElement;
  const get = (k, d) => { try { return localStorage.getItem(KEYS[k]) || d; } catch { return d; } };
  const put = (k, v) => { try { localStorage.setItem(KEYS[k], v); } catch {} };
  const prefs = { lang: get("lang", "en"), accent: get("accent", DEFAULT_ACCENT), theme: get("theme", "system"), layout: get("layout", "vertical") };
  if (!LANGUAGES[prefs.lang]) prefs.lang = "en";

  // ------------------------------------------------------------------ theme and colour
  const isDark = () => root.dataset.theme === "dark" || (!root.dataset.theme && matchMedia("(prefers-color-scheme: dark)").matches);
  function hsl(hex) {
    const n = parseInt(hex.slice(1), 16), r = (n >> 16 & 255) / 255, g = (n >> 8 & 255) / 255, b = (n & 255) / 255;
    const max = Math.max(r, g, b), min = Math.min(r, g, b), l = (max + min) / 2; let h = 0, s = 0;
    if (max !== min) {
      const d = max - min; s = l > .5 ? d / (2 - max - min) : d / (max + min);
      h = max === r ? (g - b) / d + (g < b ? 6 : 0) : max === g ? (b - r) / d + 2 : (r - g) / d + 4; h *= 60;
    }
    return [h, s, l];
  }
  function hex(h, s, l) {
    const f = n => { const k = (n + h / 30) % 12, a = s * Math.min(l, 1 - l); return Math.round(255 * (l - a * Math.max(-1, Math.min(k - 3, 9 - k, 1)))).toString(16).padStart(2, "0"); };
    return "#" + f(0) + f(8) + f(4);
  }
  function applyTheme() {
    if (prefs.theme === "light" || prefs.theme === "dark") root.dataset.theme = prefs.theme; else root.removeAttribute("data-theme");
  }
  function applyAccent() {
    const c = /^#[0-9a-f]{6}$/i.test(prefs.accent) ? prefs.accent.toLowerCase() : DEFAULT_ACCENT;
    if (c === DEFAULT_ACCENT) { ["--accent", "--accent2", "--mine"].forEach(v => root.style.removeProperty(v)); return; }
    const [h, s, l] = hsl(c), dark = isDark();
    const a = dark ? hex(h, s, Math.max(l, .68)) : hex(h, s, Math.min(l, .5));
    const a2 = hex((h + 28) % 360, Math.min(1, s + .05), dark ? Math.max(l, .74) : Math.min(l + .1, .6));
    root.style.setProperty("--accent", a); root.style.setProperty("--accent2", a2); root.style.setProperty("--mine", a);
  }
  applyTheme(); applyAccent();
  matchMedia("(prefers-color-scheme: dark)").addEventListener("change", applyAccent);

  // ------------------------------------------------------------------ language
  const SKIP = "script, style, textarea, code, pre, svg, select, [data-no-i18n], [contenteditable=true]";
  const SKIP_ATTR = "script, style, code, pre, svg, [data-no-i18n], [contenteditable=true]";   // a text box's placeholder is translated, its text never
  const ATTRS = ["placeholder", "title", "aria-label"];
  const original = new WeakMap();          // text node -> its English text
  const written = new WeakMap();           // text node -> the text this script last put there
  let dict = {}, asked = new Set(), want = new Set(), timer = null, busy = false, loadedLang = null;
  const hasWords = s => /\p{L}{2}/u.test(s);
  const norm = s => s.replace(/\s+/g, " ").trim();

  function translateText(node) {
    if (!node.parentElement || node.parentElement.closest(SKIP)) return;
    let src = original.get(node);
    if (src === undefined) { src = node.nodeValue; original.set(node, src); }
    const key = norm(src);
    if (!key || !hasWords(key) || key.length > 600) return;
    const out = prefs.lang === "en" ? null : dict[key];
    const text = out ? src.replace(src.trim(), out) : src;
    if (node.nodeValue !== text) { busy = true; node.nodeValue = text; busy = false; }
    written.set(node, text);
    if (!out && prefs.lang !== "en" && !asked.has(key)) want.add(key);
  }
  function translateAttrs(el) {
    if (el.closest(SKIP_ATTR)) return;
    for (const a of ATTRS) {
      if (!el.hasAttribute(a)) continue;
      const srcKey = "i18n" + a.replace("-", ""), shownKey = srcKey + "Shown";
      const now = el.getAttribute(a);
      if (el.dataset[srcKey] === undefined || now !== el.dataset[shownKey]) el.dataset[srcKey] = now;   // new, or the page changed it
      const src = el.dataset[srcKey], key = norm(src);
      if (!key || !hasWords(key)) continue;
      const out = prefs.lang === "en" ? null : dict[key];
      const text = out || src;
      if (now !== text) { busy = true; el.setAttribute(a, text); busy = false; }
      el.dataset[shownKey] = text;
      if (!out && prefs.lang !== "en" && !asked.has(key)) want.add(key);
    }
  }
  function walk(node) {
    if (!node) return;
    if (node.nodeType === 3) return translateText(node);
    if (node.nodeType !== 1 || node.closest(SKIP_ATTR)) return;
    translateAttrs(node);
    node.querySelectorAll("[placeholder], [title], [aria-label]").forEach(translateAttrs);
    const tw = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
    for (let t = tw.nextNode(); t; t = tw.nextNode()) translateText(t);
    if (document.title && root.dataset.i18nTitle === undefined) root.dataset.i18nTitle = document.title;
    const tsrc = root.dataset.i18nTitle;
    if (tsrc) { const parts = tsrc.split(" · "); document.title = parts.map(p => (prefs.lang !== "en" && dict[norm(p)]) || p).join(" · "); }
    schedule();
  }
  function schedule() {
    if (!want.size || prefs.lang === "en") return;
    clearTimeout(timer); timer = setTimeout(fetchMissing, 350);
  }
  async function fetchMissing() {
    const lang = prefs.lang, batch = [...want].slice(0, 200);
    batch.forEach(k => { asked.add(k); want.delete(k); });
    try {
      const r = await fetch("/api/web/i18n", { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
                                               body: JSON.stringify({ lang, strings: batch }) });
      if (r.ok && lang === prefs.lang) { Object.assign(dict, await r.json()); walk(document.body); ready(); }
    } catch {}
    if (want.size) schedule();
  }
  async function loadLanguage() {
    root.lang = prefs.lang; root.dir = RTL.has(prefs.lang) ? "rtl" : "ltr";
    if (prefs.lang !== "en" && loadedLang !== prefs.lang) {
      dict = {}; asked = new Set(); want = new Set();
      try { const r = await fetch(`/i18n/${prefs.lang}.json`, { cache: "no-cache" }); if (r.ok) dict = await r.json(); } catch {}
      loadedLang = prefs.lang;
    }
    if (document.body) walk(document.body);
    ready();
  }
  const ready = () => document.dispatchEvent(new CustomEvent("vira-i18n", { detail: { lang: prefs.lang } }));   // translations (re)loaded
  const observer = new MutationObserver(list => {
    if (busy) return;
    for (const m of list) {
      if (m.type === "characterData") {
        if (written.get(m.target) === m.target.nodeValue) continue;   // our own change, reported afterwards: not new text
        original.delete(m.target); translateText(m.target);           // the page changed the text itself
      }
      else if (m.type === "attributes") translateAttrs(m.target);
      else m.addedNodes.forEach(walk);
    }
    schedule();
  });
  function start() {
    loadLanguage();
    observer.observe(document.body, { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ATTRS });
  }
  if (document.body) start(); else document.addEventListener("DOMContentLoaded", start);

  // ------------------------------------------------------------------ changing settings
  function set(key, value) {
    if (!(key in prefs) || prefs[key] === value) return;
    prefs[key] = value; put(key, value);
    if (key === "theme") { applyTheme(); applyAccent(); }
    if (key === "accent") applyAccent();
    if (key === "lang") loadLanguage();
    document.dispatchEvent(new CustomEvent("vira-prefs", { detail: { key, value } }));
  }
  addEventListener("storage", e => {        // another tab or the page around this one changed a setting
    const key = Object.keys(KEYS).find(k => KEYS[k] === e.key);
    if (key && e.newValue && prefs[key] !== e.newValue) {
      prefs[key] = e.newValue;
      if (key === "theme") { applyTheme(); applyAccent(); } else if (key === "accent") applyAccent(); else if (key === "lang") loadLanguage();
      document.dispatchEvent(new CustomEvent("vira-prefs", { detail: { key, value: e.newValue } }));
    }
  });
  // ------------------------------------------------------------------ tables on phones
  // Pages with <body data-phone-tables> show their tables as stacked cards on narrow screens: each cell is labelled
  // with its column heading (data-label, kept up to date as the page redraws). A table with data-wide keeps scrolling.
  function phoneTables() {
    if (!document.body || !document.body.hasAttribute("data-phone-tables")) return;
    const css = document.createElement("style");
    css.textContent = `@media (max-width: 720px) {
      body[data-phone-tables] table:not([data-wide]), body[data-phone-tables] table:not([data-wide]) > tbody,
      body[data-phone-tables] table:not([data-wide]) > tbody > tr, body[data-phone-tables] table:not([data-wide]) > tbody > tr > td { display: block; width: 100%; }
      body[data-phone-tables] table:not([data-wide]) > thead { display: none; }
      body[data-phone-tables] table:not([data-wide]) > tbody > tr { padding: 12px 14px; border-bottom: 1px solid var(--line); }
      body[data-phone-tables] table:not([data-wide]) > tbody > tr:last-child { border-bottom: 0; }
      body[data-phone-tables] table:not([data-wide]) > tbody > tr > td { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px;
        padding: 4px 0 !important; border: 0 !important; text-align: right; min-width: 0; max-width: none; white-space: normal; }
      body[data-phone-tables] table:not([data-wide]) > tbody > tr > td > * { min-width: 0; }
      body[data-phone-tables] table:not([data-wide]) > tbody > tr > td[data-label]:not([data-label=""])::before { content: attr(data-label); flex: none; max-width: 42%;
        text-align: left; color: var(--muted); font-size: 12px; font-weight: 600; padding-top: 2px; }
      body[data-phone-tables] table:not([data-wide]) > tbody > tr > td:not([data-label]), body[data-phone-tables] table:not([data-wide]) > tbody > tr > td[data-label=""] { display: block; text-align: left; }
      body[data-phone-tables] table:not([data-wide]) > tbody > tr > td:empty { display: none; }
    }`;
    document.head.appendChild(css);
    const label = () => document.querySelectorAll("table:not([data-wide])").forEach(table => {
      const heads = [];
      table.querySelectorAll(":scope > thead > tr:first-child > th").forEach(th => {
        const text = th.textContent.replace(/[▲▼↕]/g, "").trim();
        for (let i = 0; i < (th.colSpan || 1); i++) heads.push(text);
      });
      table.querySelectorAll(":scope > tbody > tr").forEach(tr => {
        let col = 0;
        for (const td of tr.children) {
          const text = td.colSpan > 1 ? "" : heads[col] || "";
          if (td.getAttribute("data-label") !== text) td.setAttribute("data-label", text);
          col += td.colSpan || 1;
        }
      });
    });
    let queued = false;
    new MutationObserver(() => { if (!queued) { queued = true; requestAnimationFrame(() => { queued = false; label(); }); } })
      .observe(document.body, { childList: true, subtree: true });
    label();
  }
  if (document.body) phoneTables(); else document.addEventListener("DOMContentLoaded", phoneTables);

  // ------------------------------------------------------------------ pagination
  // const part = ViraUI.page(list, state, size)        -> the rows of the current page (state.page is kept in range)
  // ViraUI.pager(element, list.length, state, redraw, size) -> "Showing 26-50 of 132", Previous / numbers / Next
  // Set state.page = 1 when a search or filter changes.
  const PAGE_SIZE = 25;
  function page(list, state, size = PAGE_SIZE) {
    const pages = Math.max(1, Math.ceil(list.length / size));
    state.page = Math.min(Math.max(1, state.page || 1), pages);
    return list.slice((state.page - 1) * size, state.page * size);
  }
  let pagerCss = false;
  function pager(el, total, state, redraw, size = PAGE_SIZE) {
    if (!el) return;
    if (!pagerCss) {
      pagerCss = true;
      const css = document.createElement("style");
      css.textContent = `.vpager { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; padding: 12px 14px; border-top: 1px solid var(--line); font-size: 13px; color: var(--muted); }
        .vpager:empty { display: none; }
        .vpager .pg { display: flex; align-items: center; gap: 4px; flex-wrap: wrap; }
        .vpager button { min-width: 34px; height: 34px; padding: 0 10px; border-radius: 10px; border: 1px solid var(--line); background: var(--surface); color: var(--ink);
          font: inherit; font-size: 13px; font-weight: 600; cursor: pointer; display: inline-flex; align-items: center; justify-content: center; gap: 4px; }
        .vpager button:hover:not(:disabled) { border-color: var(--accent); color: var(--accent); }
        .vpager button.on { background: var(--accent); border-color: var(--accent); color: #fff; }
        .vpager button:disabled { opacity: .45; cursor: default; }
        .vpager .gap { padding: 0 4px; color: var(--faint); }
        @media (max-width: 560px) { .vpager { justify-content: center; } .vpager .num:not(.on) { display: none; } .vpager .gap { display: none; } }`;
      document.head.appendChild(css);
    }
    el.classList.add("vpager");
    const pages = Math.ceil(total / size);
    if (pages <= 1) { el.innerHTML = ""; return; }
    const cur = Math.min(Math.max(1, state.page || 1), pages), t = s => api.t(s);
    const nums = [...new Set([1, cur - 1, cur, cur + 1, pages])].filter(n => n >= 1 && n <= pages).sort((a, b) => a - b);
    let last = 0, buttons = "";
    for (const n of nums) {
      if (n - last > 1) buttons += '<span class="gap">…</span>';
      buttons += `<button type="button" class="num${n === cur ? " on" : ""}" data-pg="${n}"${n === cur ? ' aria-current="page"' : ""}>${n}</button>`;
      last = n;
    }
    el.innerHTML = `<span>${t("Showing")} <b>${(cur - 1) * size + 1}–${Math.min(cur * size, total)}</b> ${t("of")} <b>${total}</b></span>
      <span class="pg"><button type="button" data-pg="${cur - 1}"${cur === 1 ? " disabled" : ""} aria-label="${t("Previous page")}">‹ ${t("Previous")}</button>${buttons}
      <button type="button" data-pg="${cur + 1}"${cur === pages ? " disabled" : ""} aria-label="${t("Next page")}">${t("Next")} ›</button></span>`;
    el.onclick = e => {
      const b = e.target.closest("[data-pg]"); if (!b || b.disabled) return;
      state.page = +b.dataset.pg; redraw();
      const top = el.closest("section, main, .panel, .tablebox, body");
      if (top && top.getBoundingClientRect().top < 0) top.scrollIntoView({ behavior: "smooth", block: "start" });
    };
  }

  const api = window.ViraUI = { LANGUAGES, ENGLISH_NAMES, flag, DEFAULT_ACCENT, prefs, set, t: s => (prefs.lang !== "en" && dict[norm(s)]) || s, page, pager, PAGE_SIZE };
})();
