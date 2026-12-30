// "Make a flipbook" dialog: turns one of the user's documents (PDF, Word, PowerPoint) into a flipbook,
// with an optional logo. Used by My documents and the document previewer.
//   ViraFlipbook.canConvert("report.pdf")  -> true
//   ViraFlipbook.open(documentId, "report.pdf")
window.ViraFlipbook = (() => {
  const TYPES = ["pdf", "docx", "doc", "rtf", "pptx", "ppt"];
  const embed = new URLSearchParams(location.search).get("embed") === "web";
  const esc = t => String(t ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
  let styled = false;

  function style() {
    if (styled) return; styled = true;
    const css = document.createElement("style");
    css.textContent = `
      .vfb-back { position: fixed; inset: 0; z-index: 50; display: grid; place-items: center; padding: 16px; background: rgba(10,9,20,.5); backdrop-filter: blur(4px); }
      .vfb { width: min(440px, 100%); background: var(--surface, #fff); color: var(--ink, #16142b); border: 1px solid var(--line, #e7e6f2);
             border-radius: 20px; padding: 22px; box-shadow: 0 24px 60px -20px rgba(0,0,0,.45); font: 15px/1.5 "Segoe UI Variable Text", "Segoe UI", system-ui, sans-serif; }
      .vfb-head { display: flex; gap: 12px; align-items: center; margin-bottom: 14px; }
      .vfb-head img { width: 56px; } .vfb-head b { display: block; font-size: 18px; } .vfb-head span { display: block; font-size: 13px; color: var(--muted, #625f7d); overflow-wrap: anywhere; }
      .vfb-logo { display: flex; align-items: center; gap: 10px; padding: 10px 12px; border-radius: 12px; border: 1px dashed var(--line, #e7e6f2); cursor: pointer; margin-bottom: 14px; }
      .vfb-logo:hover { border-color: var(--accent, #5b5bd6); }
      .vfb-logo img { height: 34px; max-width: 110px; object-fit: contain; background: #fff; border-radius: 6px; padding: 2px; }
      .vfb-logo b { display: block; font-size: 14px; } .vfb-logo small { display: block; font-size: 12.5px; color: var(--muted, #625f7d); }
      .vfb-logo .x { margin-left: auto; border: 0; background: none; color: var(--muted, #625f7d); cursor: pointer; font: inherit; font-size: 13px; }
      .vfb input[type=password] { width: 100%; padding: 10px 12px; border-radius: 10px; border: 1.5px solid var(--line, #e7e6f2); background: transparent;
                                  color: inherit; font: inherit; margin-bottom: 8px; outline: none; }
      .vfb input[type=password]:focus { border-color: var(--accent, #5b5bd6); }
      .vfb-msg { font-size: 13.5px; margin: 0 0 12px; } .vfb-msg.err { color: #e5484d; font-weight: 600; }
      .vfb-row { display: flex; gap: 8px; justify-content: flex-end; flex-wrap: wrap; }
      .vfb-btn { display: inline-flex; align-items: center; gap: 8px; padding: 10px 16px; border-radius: 11px; border: 0; cursor: pointer; font: inherit; font-weight: 600;
                 color: #fff; background: linear-gradient(135deg, var(--accent, #5b5bd6), var(--accent2, #8b5cf6)); text-decoration: none; }
      .vfb-btn.ghost { background: transparent; color: var(--muted, #625f7d); border: 1px solid var(--line, #e7e6f2); }
      .vfb-btn:disabled { opacity: .6; cursor: progress; }
      .vfb-spin { width: 16px; height: 16px; border-radius: 50%; border: 2.5px solid rgba(255,255,255,.4); border-top-color: #fff; animation: vfbspin .8s linear infinite; }
      @keyframes vfbspin { to { transform: rotate(360deg); } }`;
    document.head.appendChild(css);
  }

  function open(id, name) {
    style();
    let logo = null, pending = null;
    const back = document.createElement("div"); back.className = "vfb-back";
    back.innerHTML = `<div class="vfb" role="dialog" aria-modal="true" aria-label="Make a flipbook">
      <div class="vfb-head"><img src="/static/brand/vira-pose-sit.png" alt=""><div><b>Make a flipbook</b><span data-no-i18n>${esc(name)}</span></div></div>
      <div class="vfb-logo" data-part="logo"><img hidden alt=""><div><b>Add your logo</b><small>Optional · shown at the top of the flipbook</small></div>
        <button class="x" type="button" hidden>Remove</button></div>
      <input type="file" accept="image/png,image/jpeg,image/webp" hidden>
      <div data-part="pw" hidden><p class="vfb-msg">This document is password-protected. Enter its password to continue.</p>
        <input type="password" placeholder="Password" autocomplete="off"></div>
      <p class="vfb-msg" data-part="msg" hidden></p>
      <div class="vfb-row"><button class="vfb-btn ghost" type="button" data-act="close">Cancel</button>
        <button class="vfb-btn" type="button" data-act="go">Make flipbook</button></div></div>`;
    document.body.appendChild(back);
    const $ = sel => back.querySelector(sel), go = $('[data-act="go"]'), msg = $('[data-part="msg"]');
    const picker = $('input[type=file]'), box = $('[data-part="logo"]'), img = box.querySelector("img"), x = box.querySelector(".x");
    const close = () => back.remove();
    const say = (text, err) => { msg.hidden = !text; msg.textContent = text || ""; msg.classList.toggle("err", !!err); };
    $('[data-act="close"]').onclick = close;
    back.addEventListener("click", e => { if (e.target === back) close(); });
    box.addEventListener("click", e => { if (e.target !== x) picker.click(); });
    picker.onchange = () => {
      const f = picker.files[0]; if (!f) return;
      if (f.size > 2 * 1024 * 1024) { picker.value = ""; return say("The logo is larger than 2 MB. Please use a smaller picture.", true); }
      logo = f; img.src = URL.createObjectURL(f); img.hidden = false; x.hidden = false; box.querySelector("b").textContent = f.name; say("");
    };
    x.onclick = e => { e.stopPropagation(); logo = null; picker.value = ""; img.hidden = true; x.hidden = true; box.querySelector("b").textContent = "Add your logo"; };

    const done = r => {
      box.hidden = true; $('[data-part="pw"]').hidden = true;
      say(`Your flipbook is ready: ${r.pages} page${r.pages === 1 ? "" : "s"}.`);
      go.disabled = false; go.innerHTML = "Open flipbook →";
      go.onclick = () => { location.href = r.url + (embed ? "?embed=web" : ""); };
      $('[data-act="close"]').textContent = "Close";
    };
    const handle = async resp => {
      const r = await resp.json().catch(() => ({ error: "Something went wrong. Please try again." }));
      if (!resp.ok) { say(r.error, true); return false; }
      if (r.password_required) {
        pending = r.pending; box.hidden = true; $('[data-part="pw"]').hidden = false;
        say(r.wrong ? `That password is incorrect. ${r.attempts_left} ${r.attempts_left === 1 ? "try" : "tries"} left.` : "", !!r.wrong);
        $('input[type=password]').value = ""; $('input[type=password]').focus();
        return false;
      }
      done(r); return true;
    };
    go.onclick = async () => {
      go.disabled = true; go.innerHTML = `<span class="vfb-spin"></span>Making flipbook…`; say("");
      try {
        let resp;
        if (pending) {
          resp = await fetch("/api/web/documents/flipbook-password", { method: "POST", credentials: "same-origin",
            headers: { "Content-Type": "application/json" }, body: JSON.stringify({ pending, password: $('input[type=password]').value }) });
        } else {
          const form = new FormData(); if (logo) form.append("logo", logo, logo.name);
          resp = await fetch(`/api/web/documents/${encodeURIComponent(id)}/flipbook`, { method: "POST", credentials: "same-origin", body: form });
        }
        if (await handle(resp)) return;
      } catch { say("Couldn't reach VIRA. Check your connection and try again.", true); }
      go.disabled = false; go.innerHTML = pending ? "Unlock and make flipbook" : "Make flipbook";
    };
    $('input[type=password]').addEventListener("keydown", e => { if (e.key === "Enter") go.click(); });
  }

  const canConvert = name => TYPES.includes(String(name).split(".").pop().toLowerCase());
  return { open, canConvert };
})();
