"""VIRA Sign end to end on the 8097 test server: made-up sender, colleague, outside signer and copies; no real email."""
import asyncio, base64, io, json, os, re, subprocess, sys, time, types
S = os.environ.get("VIRA_E2E_DIR") or os.path.dirname(os.path.abspath(__file__))
D = os.path.join(S, ".out"); os.makedirs(D, exist_ok=True)
_src = open(os.path.join(S, "acc_ui3.py"), encoding="utf-8").read().split("\nasync def main():")[0]
U = types.ModuleType("U"); U.__file__ = os.path.join(S, "acc_ui3.py"); exec(_src, U.__dict__)
U.B = "http://127.0.0.1:8097"
import pymupdf, aiohttp
import sign_module as SM
OUT = os.path.join(D, "outbox.jsonl")
STAFF2 = "11111111-2222-3333-4444-777700000003"
R = []
def ok(c, t): R.append(bool(c)); print(("PASS " if c else "FAIL ") + t, flush=True)
def outbox():
    return [json.loads(l) for l in open(OUT, encoding="utf-8")] if os.path.exists(OUT) else []
def link_for(to):
    for m in reversed(outbox()):
        if m["kind"] == "mail" and m["to"] == to:
            x = re.search(r"/sign/do/([A-Za-z0-9_-]{20,80})", m["body"])
            if x: return x.group(1)
doc = pymupdf.open()
for i in range(2):
    p = doc.new_page(); p.insert_text((72, 90), f"Made-up services agreement TEST-SIGN page {i + 1}", fontsize=15)
    p.insert_text((72, 700), "Signature: ____________________      Date: ____________", fontsize=11)
PDF = doc.tobytes()

async def put_file(ws, sel, name, data, mime):
    b64 = base64.b64encode(data).decode()
    return await U.js(ws, f"""(() => {{ const b = Uint8Array.from(atob({b64!r}), c => c.charCodeAt(0)); const dt = new DataTransfer();
        dt.items.add(new File([b], {name!r}, {{ type: {mime!r} }})); const el = document.querySelector({sel!r}); el.files = dt.files;
        el.dispatchEvent(new Event('change', {{ bubbles: true }})); return 1; }})()""")
async def setv(ws, sel, v):
    return await U.js(ws, f"(() => {{ const e = document.querySelector({sel!r}); e.value = {v!r}; e.dispatchEvent(new Event('input', {{bubbles:true}})); return 1; }})()")
async def click(ws, sel):
    return await U.js(ws, f"(() => {{ const e = document.querySelector({sel!r}); if (!e) return 'missing'; e.click(); return 1; }})()")

async def _no_mail(*a, **k): return None
async def _no_teams(*a, **k): return True
SM._send_mail = _no_mail; SM._teams = _no_teams

async def main():
    if os.path.exists(OUT): os.remove(OUT)
    proc = subprocess.Popen([U.EDGE, "--headless=new", "--remote-debugging-port=9399", "--user-data-dir=" + os.path.join(D, "edge_sign"), "about:blank"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        async with aiohttp.ClientSession() as s:
            for _ in range(40):
                try: t = await (await s.get("http://127.0.0.1:9399/json")).json(); break
                except Exception: await asyncio.sleep(0.5)
            async with s.ws_connect(next(x for x in t if x["type"] == "page")["webSocketDebuggerUrl"], max_msg_size=0) as ws:
                await U.cdp(ws, "Emulation.setDeviceMetricsOverride", width=1280, height=860, deviceScaleFactor=1, mobile=False)
                await U.cdp(ws, "Page.enable"); await U.cdp(ws, "Network.enable")
                # ---------------- sender: new document
                await U.go(ws, U.STAFF, "Sam Staff", "/sign")
                ok(await U.until(ws, "!!document.querySelector('#tabs .tab')", 30), "sign page loads with tabs")
                await U.shot(ws, "sign/01_home.png")
                await click(ws, "#new")
                await U.until(ws, "!!document.getElementById('pick')", 10)
                await put_file(ws, "#pick", "Services agreement TEST.pdf", PDF, "application/pdf")
                await U.until(ws, "!!document.getElementById('docs')", 60); await click(ws, "#next")
                ok(await U.until(ws, "!!document.getElementById('people')", 60), "upload -> People step")
                await click(ws, "#addp"); await click(ws, "#addp")
                rows = ".person"
                await U.js(ws, """(() => { const r = [...document.querySelectorAll('.person')];
                   const set = (el, v) => { el.value = v; };
                   set(r[0].querySelector('.nm'), 'Cole Colleague'); set(r[0].querySelector('.em'), 'colleague@example.com');
                   set(r[1].querySelector('.nm'), 'Olu Outside'); set(r[1].querySelector('.em'), 'outside@example.org');
                   set(r[2].querySelector('.nm'), 'Cara Copy'); set(r[2].querySelector('.em'), 'copy@example.net'); r[2].querySelector('.rl').value = 'cc';
                   document.getElementById('seq').click(); return 1; })()""")
                await U.until(ws, "document.querySelectorAll('.person .ord').length === 3", 5)
                await setv(ws, "#message", "Please sign the made-up agreement.")
                await setv(ws, "#esubj", "TEST please sign the agreement")
                # directory search box
                await U.js(ws, "(() => { const e = document.querySelector('.person .nm'); e.focus(); e.value = 'Col'; e.dispatchEvent(new Event('input')); return 1; })()")
                ok(await U.until(ws, "!!document.querySelector('.sugg button')", 10), "people step: colleague suggestions appear")
                await U.shot(ws, "sign/02_people.png")
                await U.js(ws, "(() => { const e = document.querySelector('.person .nm'); e.value = 'Cole Colleague'; e.blur(); return 1; })()")
                await click(ws, "#next")
                ok(await U.until(ws, "!!document.getElementById('canvas') && document.querySelectorAll('.pg img').length === 2", 20), "People -> Fields editor (three panels, 2 pages)")
                await U.until(ws, "[...document.querySelectorAll('.pg img')].every(i => i.complete && i.naturalWidth > 0)", 20)
                # place fields: signer 1 signature + date on page 1; signer 2 signature, name, text, checkbox
                await U.js(ws, "addField('signature', 0, 0.3, 0.80); addField('date', 0, 0.75, 0.81); 1")
                await U.js(ws, "(() => { document.querySelectorAll('#signers .signer')[1].click(); return 1; })()")
                await U.js(ws, "addField('signature', 1, 0.3, 0.80); addField('name', 1, 0.3, 0.6); addField('text', 1, 0.6, 0.6); addField('checkbox', 1, 0.15, 0.5); addField('initials', 0, 0.85, 0.95); 1")
                await U.js(ws, "document.querySelector('#tools .tool[data-type=\"text\"]').click(); 1")       # click-to-add also works
                await asyncio.sleep(1.5)
                n = await U.js(ws, "W.fields.length")
                ok(n == 8, f"editor: 8 fields placed ({n})")
                await U.shot(ws, "sign/03_editor.png")
                # remove the extra text field via its × button
                await U.js(ws, "removeField(W.fields[W.fields.length - 1].id); 1")
                await click(ws, "#next")
                ok(await U.until(ws, "/Ready to send/.test(document.getElementById('stage').innerText)", 20), "Fields -> Review")
                await U.shot(ws, "sign/04_review.png")
                await click(ws, "#next")
                ok(await U.until(ws, "document.getElementById('wiz').hidden && /In progress/.test(document.querySelector('.tab.on')?.innerText || '')", 30), "sent: back on the list, In progress tab")
                await asyncio.sleep(1)
                await U.shot(ws, "sign/05_inprogress.png")
                env = SM._one("SELECT TOP 1 * FROM dbo.SignEnvelopes WHERE OwnerOid = ? ORDER BY Id DESC", (U.STAFF,))
                recs = SM._recipients(env["Id"])
                ok(env["Status"] == "sent" and env["EmailSubject"] == "TEST please sign the agreement", "envelope sent with the custom subject")
                ok([r["Status"] for r in recs] == ["sent", "created", "created"] and recs[0]["Oid"] == STAFF2 and recs[1]["Oid"] is None,
                   "sign in order: only signer 1 (a colleague) invited; outside signer waits")
                mails = [m for m in outbox() if m["kind"] == "mail"]
                inv = [m for m in mails if m["subject"] == "TEST please sign the agreement"]
                ok(len(inv) == 1 and inv[0]["to"] == "colleague@example.com" and "/sign/do/" in inv[0]["body"], "signer 1: invitation with link, custom subject")
                nxt = [m for m in mails if m["to"] == "outside@example.org"]
                ok(len(nxt) == 1 and nxt[0]["subject"].startswith("Coming up for your signature") and "signer number 2" in nxt[0]["body"]
                   and "Cole Colleague" in nxt[0]["body"] and "/sign/do/" not in nxt[0]["body"], "signer 2: heads-up at send (place, who's before, no link yet)")
                cc = [m for m in mails if m["to"] == "copy@example.net"]
                ok(len(cc) == 1 and cc[0]["subject"].startswith("You'll get a copy"), "copy recipient: told a copy will follow")
                ok(len(mails) == 3, f"everyone got exactly one email at send ({len(mails)})")
                # remind from the document: the per-person button and a note
                await U.js(ws, "document.querySelector('.tab[data-tab=sent]').click(); 1")
                await U.until(ws, "!!document.querySelector('.row[data-id]')", 10)
                await click(ws, ".row[data-id]")
                await U.until(ws, "!!document.querySelector('[data-remind]')", 10)
                ok(await U.js(ws, "document.querySelectorAll('[data-remind]').length") == 1, "drawer: Remind only next to the person whose turn it is")
                await click(ws, "[data-remind]")
                await U.until(ws, "!!document.getElementById('rnote')", 5)
                await setv(ws, "#rnote", "TEST note: we need this by Friday.")
                await U.shot(ws, "sign/20_remind_box.png")
                await click(ws, "#rsend")
                ok(await U.until(ws, "/Last reminded/.test(document.getElementById('drawer').innerText)", 15), "reminded: 'Last reminded' shown on the person")
                rem = [m for m in outbox() if m["kind"] == "mail" and m["subject"].startswith("Reminder:")]
                ok(len(rem) == 1 and rem[0]["to"] == "colleague@example.com" and "TEST note: we need this by Friday." in rem[0]["body"] and "/sign/do/" in rem[0]["body"],
                   "reminder email: same link plus the sender's note")
                await U.shot(ws, "sign/21_reminded.png")
                await click(ws, "#remind"); await U.until(ws, "!!document.getElementById('rsend')", 5); await click(ws, "#rsend")
                ok(await U.until(ws, "/less than an hour ago/.test(document.getElementById('rerr')?.innerText || '')", 10), "second reminder within the hour: refused with a clear message")
                await U.js(ws, "document.getElementById('dx').click(); 1")
                ok(any(m["kind"] == "teams" and m["to"] == "colleague@example.com" for m in outbox()), "colleague also gets a Teams message")
                tok1 = link_for("colleague@example.com")
                # wrong person opens the colleague's link
                await U.go(ws, U.STAFF, "Sam Staff", f"/sign/do/{tok1}")
                ok(await U.until(ws, "/for someone else/.test(document.body.innerText)", 20), "someone else signed in: refused")
                # ---------------- colleague signs
                await U.go(ws, STAFF2, "Cole Colleague", f"/sign/do/{tok1}")
                ok(await U.until(ws, "!!document.getElementById('ok')", 20), "colleague: consent screen")
                await U.shot(ws, "sign/06_consent.png")
                await click(ws, "#ok"); await click(ws, "#go")
                ok(await U.until(ws, "!!document.getElementById('next') && document.querySelectorAll('.f').length === 2", 20), "colleague: document with their 2 fields (signature, date)")
                await U.until(ws, "[...document.querySelectorAll('.pg img')].every(i => i.complete && i.naturalWidth > 0)", 20)
                await click(ws, "#next")
                await asyncio.sleep(1)
                await U.shot(ws, "sign/07_signing.png")
                await click(ws, ".f.todo")
                ok(await U.until(ws, "!!document.querySelector('.dlg #tname')", 10), "signature pop-up opens on the Type tab")
                await asyncio.sleep(.6)
                await U.shot(ws, "sign/08_popup_type.png")
                await U.js(ws, "document.querySelector('.tab[data-t=draw]').click(); 1")
                await U.js(ws, """(() => { const c = document.querySelector('.pad canvas'), r = c.getBoundingClientRect();
                  const ev = (t, x, y) => c.dispatchEvent(new PointerEvent(t, { clientX: r.left + x, clientY: r.top + y, pointerId: 1, bubbles: true }));
                  c.setPointerCapture = () => {}; ev('pointerdown', 40, 100); for (let i = 0; i < 30; i++) ev('pointermove', 40 + i * 12, 100 + Math.sin(i / 3) * 40); ev('pointerup', 400, 100); return 1; })()""")
                await U.shot(ws, "sign/09_popup_draw.png")
                await click(ws, "#adopt")
                ok(await U.until(ws, "!document.querySelector('.modal') && !!document.querySelector('.f.done img')", 10), "drawn signature placed")
                await U.js(ws, "(() => { const t = document.querySelector('.f.todo'); t && t.click(); return 1; })()")    # initials: pop-up
                await U.until(ws, "!!document.querySelector('.dlg #tname')", 10); await click(ws, "#adopt")
                ok(await U.until(ws, "!document.getElementById('finish').disabled", 10), "all fields done: Finish enabled")
                await U.shot(ws, "sign/10_ready.png")
                await click(ws, "#finish")
                ok(await U.until(ws, "/you've signed/i.test(document.body.innerText)", 20), "colleague signed")
                await asyncio.sleep(2)
                recs = SM._recipients(env["Id"])
                ok(recs[0]["Status"] == "signed" and recs[0]["VerifiedBy"] == "Microsoft work account" and recs[1]["Status"] == "sent",
                   "next signer (outside) invited after the colleague signed")
                ok(SM._one("SELECT Image FROM dbo.SignSaved WHERE Oid = ? AND Kind = 'signature'", (STAFF2,)) is not None, "colleague's signature saved for next time")
                # ---------------- outside signer
                tok2 = link_for("outside@example.org")
                await U.cdp(ws, "Network.clearBrowserCookies")
                await U.cdp(ws, "Page.navigate", url=U.B + f"/sign/do/{tok2}")
                ok(await U.until(ws, "!!document.getElementById('send')", 20), "outside signer: asked to confirm by email code")
                await U.shot(ws, "sign/11_code.png")
                await click(ws, "#send")
                await U.until(ws, "!!document.getElementById('code')", 10)
                code = re.search(r"Your VIRA Sign code: (\d{6})", [m for m in outbox() if m["kind"] == "mail" and m["to"] == "outside@example.org"][-1]["subject"]).group(1)
                await setv(ws, "#code", "000000" if code != "000000" else "111111")
                ok(await U.until(ws, "/tries left/.test(document.getElementById('cerr').innerText)", 10), "wrong code refused, tries left shown")
                await setv(ws, "#code", code)
                ok(await U.until(ws, "!!document.getElementById('ok')", 15), "right code: consent screen")
                await click(ws, "#ok"); await click(ws, "#go")
                await U.until(ws, "!!document.getElementById('next')", 15)
                await U.until(ws, "[...document.querySelectorAll('.pg img')].every(i => i.complete && i.naturalWidth > 0)", 20)
                await click(ws, "#explain")
                ok(await U.until(ws, "/STANDIN explanation/.test(document.getElementById('ex')?.innerText || '')", 20), "Explain this document answers (stand-in AI)")
                await U.shot(ws, "sign/12_explain.png")
                await U.js(ws, "document.querySelector('.modal [data-x]').click(); 1")
                await U.js(ws, """(() => { const t = [...document.querySelectorAll('.f input[type=text]')];
                    t.forEach(i => { if (!i.value) { i.value = 'Lagos office'; i.dispatchEvent(new Event('input')); } }); return 1; })()""")
                await U.js(ws, "(() => { const c = document.querySelector('.f input[type=checkbox]'); c.checked = true; c.dispatchEvent(new Event('change')); return 1; })()")
                for i in range(3):                     # initials and signature: one pop-up each
                    if not await U.js(ws, "!!document.querySelector('.f.todo')"): break
                    await click(ws, ".f.todo")
                    await U.until(ws, "!!document.querySelector('.dlg #tname')", 10)
                    if i == 0: ok(not await U.js(ws, "!!document.getElementById('keep')"), "outside signer: no 'save for next time'")
                    await click(ws, "#adopt"); await asyncio.sleep(.5)
                await U.until(ws, "!document.getElementById('finish').disabled", 10)
                await U.shot(ws, "sign/13_outside_ready.png")
                await click(ws, "#finish")
                ok(await U.until(ws, "/you've signed/i.test(document.body.innerText)", 20), "outside signer signed")
                for _ in range(40):
                    env = SM._one("SELECT * FROM dbo.SignEnvelopes WHERE Id = ?", (env["Id"],))
                    if env["Status"] == "completed": break
                    await asyncio.sleep(.5)
                ok(env["Status"] == "completed" and env["FinalHash"], "everyone signed: envelope completed")
                signed = SM._get_file(env["Id"], "signed")
                open(os.path.join(D, "flow_signed.pdf"), "wb").write(signed)
                d2 = pymupdf.open(stream=signed)
                ok(d2.page_count >= 3 and "Certificate of completion" in d2[2].get_text() and "Lagos office" in d2[1].get_text(), "signed PDF: values stamped + certificate page")
                d2[2].get_pixmap(dpi=70).save(os.path.join(D, "flow_cert.png")); d2[0].get_pixmap(dpi=70).save(os.path.join(D, "flow_p1.png"))
                from pyhanko.pdf_utils.reader import PdfFileReader
                from pyhanko.sign.validation import validate_pdf_signature
                from pyhanko_certvalidator import ValidationContext
                from asn1crypto import x509 as ax
                der, src = SM.certificate_der()
                st = await asyncio.to_thread(lambda: validate_pdf_signature(PdfFileReader(io.BytesIO(signed)).embedded_signatures[0], ValidationContext(trust_roots=[ax.Certificate.load(der)])))
                ok(st.intact and st.valid and src == "vira", f"seal valid with VIRA's own certificate ({src})")
                done = [m for m in outbox() if m["kind"] == "mail" and m["subject"].startswith("Completed:")]
                ok(sorted(m["to"] for m in done) == sorted(["colleague@example.com", "outside@example.org", "copy@example.net", "x@example.com"])
                   and all(m["attachments"] for m in done), f"signed copy emailed with attachment to signers, copy and sender ({len(done)})")
                import webchat_module as wc
                mydocs = [f for f in (wc.FILES / "downloads").iterdir() if (f / "meta.json").exists() and json.loads((f / "meta.json").read_text()).get("source") == "sign"
                          and json.loads((f / "meta.json").read_text()).get("oid") == U.STAFF]
                ok(len(mydocs) >= 1, "signed copy in My documents as VIRA Sign (OneDrive > VIRA > VIRA Sign)")
                # outside signer downloads via their link
                await U.cdp(ws, "Page.navigate", url=U.B + f"/sign/do/{tok2}")
                ok(await U.until(ws, "/Everyone has signed/.test(document.body.innerText)", 15), "outside signer's link now offers the signed copy")
                # ---------------- sender: drawer + send by email
                await U.go(ws, U.STAFF, "Sam Staff", "/sign")
                await U.until(ws, "!!document.querySelector('#tabs .tab')", 20)
                await U.js(ws, "document.querySelector('.tab[data-tab=completed]').click(); 1")
                await U.until(ws, "!!document.querySelector('.row[data-id]')", 10)
                await click(ws, ".row[data-id]")
                ok(await U.until(ws, "!document.getElementById('drawer').hidden && !!document.getElementById('share')", 10), "completed document: drawer with Send by email")
                await U.shot(ws, "sign/14_drawer.png")
                await click(ws, "#share")
                await U.until(ws, "!!document.querySelector('.compose #cq')", 10)
                await U.js(ws, "(() => { const i = document.getElementById('cq'); i.focus(); i.value = 'Test'; i.dispatchEvent(new Event('input')); return 1; })()")
                await U.until(ws, "document.querySelectorAll('.chips .sugg button').length >= 2", 10)
                await U.js(ws, "(() => { const b = [...document.querySelectorAll('.chips .sugg button')]; b[0].dispatchEvent(new MouseEvent('mousedown', {bubbles:true})); return 1; })()")
                await U.js(ws, "(() => { const i = document.getElementById('cq'); i.focus(); i.value = 'Test D'; i.dispatchEvent(new Event('input')); return 1; })()")
                await U.until(ws, "[...document.querySelectorAll('.chips .sugg button')].some(b => /Test Dept/.test(b.innerText))", 10)
                await U.js(ws, "(() => { [...document.querySelectorAll('.chips .sugg button')].find(b => /Test Dept/.test(b.innerText)).dispatchEvent(new MouseEvent('mousedown', {bubbles:true})); return 1; })()")
                await U.js(ws, "(() => { const i = document.getElementById('cq'); i.value = 'partner@example.org'; i.dispatchEvent(new KeyboardEvent('keydown', {key:'Enter', bubbles:true})); return 1; })()")
                ok(await U.until(ws, "document.querySelectorAll('.chip').length === 3 && /Reaches 6 people/.test(document.getElementById('reach').innerText)", 15),
                   "recipients: group + department + typed email reach 6 people")
                ok(await U.until(ws, "/Group Person0|Hi Group/.test(document.getElementById('pframe').srcdoc)", 10), "live preview shows the first recipient's name")
                await asyncio.sleep(.8)
                await U.shot(ws, "sign/15_compose.png")
                await U.js(ws, "document.querySelector('#cstyle [data-s=plain]').click(); 1"); await asyncio.sleep(1)
                await U.shot(ws, "sign/16_compose_plain.png")
                await click(ws, "#csend")
                await asyncio.sleep(3)
                shares = [m for m in outbox() if m["kind"] == "share"]
                ok(len(shares) == 6 and all(len(m["to"]) == 1 and m["files"][0][0].endswith("(signed).pdf") for m in shares)
                   and any("Hi Group" in m["body"] for m in shares), f"Send by email: one personalised email each with the signed PDF ({len(shares)})")
                ev = [e["Action"] for e in SM._events(env["Id"])]
                ok("shared" in ev, "history records the send")
                await U.go(ws, U.STAFF, "Sam Staff", "/sign")
                await U.until(ws, "!!document.querySelector('#tabs .tab')", 20)
                # phone width
                await U.cdp(ws, "Emulation.setDeviceMetricsOverride", width=390, height=800, deviceScaleFactor=2, mobile=True)
                await U.cdp(ws, "Page.navigate", url=U.B + f"/sign/do/{tok2}"); await asyncio.sleep(2)
                await U.shot(ws, "sign/17_phone_done.png")
        # ---------------- the rest through the API: decline, cancel, remind, expiry, code lockout
        async with aiohttp.ClientSession(cookies={U.web_auth.SESSION_COOKIE: U.cookie(U.STAFF, "Sam Staff")}) as h:
            async def new(signers):
                fd = aiohttp.FormData(); fd.add_field("file", PDF, filename="Second TEST.pdf", content_type="application/pdf")
                pid = (await (await h.post(U.B + "/api/web/sign/upload", data=fd)).json())["id"]
                body = {"title": "Second TEST", "recipients": [{"key": f"k{i}", "name": n, "email": e, "role": "signer"} for i, (n, e) in enumerate(signers)],
                        "fields": [{"recipient": f"k{i}", "type": "signature", "page": 0, "x": .1, "y": .1 + i * .1, "w": .2, "h": .05} for i in range(len(signers))]}
                r = await h.put(U.B + f"/api/web/sign/{pid}", json=body); assert r.status == 200, await r.text()
                return pid
            pid = await new([("Pat Partner", "pat@example.org")])
            r = await h.post(U.B + f"/api/web/sign/{pid}/send", json={}); ok(r.status == 200, "API: second document sent")
            e2 = SM._envelope(pid); tok = link_for("pat@example.org")
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as anon:
                st = await anon.get(U.B + f"/api/sign/r/{tok}"); ok(st.status == 401 and (await st.json()).get("need") == "code", "API: outside signer needs a code")
                await anon.post(U.B + f"/api/sign/r/{tok}/code", json={})
                for i in range(5):
                    r = await anon.post(U.B + f"/api/sign/r/{tok}/verify", json={"code": "999999" if i % 2 else "888888"})
                ok(r.status == 429, "API: 5 wrong codes -> blocked for 15 minutes")
                r = await anon.post(U.B + f"/api/sign/r/{tok}/finish", json={"values": {}})
                ok(r.status == 401, "API: can't finish without confirming identity")
            SM._db("UPDATE dbo.SignRecipients SET CodeBlockedUntil = NULL WHERE EnvelopeId = ?", (e2["Id"],))
            async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as anon:
                await asyncio.sleep(46)        # codes can be asked for once every 45 seconds
                await anon.post(U.B + f"/api/sign/r/{tok}/code", json={})
                code = re.search(r"code: (\d{6})", [m for m in outbox() if m["kind"] == "mail" and m["to"] == "pat@example.org"][-1]["subject"]).group(1)
                r = await anon.post(U.B + f"/api/sign/r/{tok}/verify", json={"code": code}); ok(r.status == 200, "API: right code accepted after the block")
                await anon.post(U.B + f"/api/sign/r/{tok}/consent", json={})
                r = await anon.post(U.B + f"/api/sign/r/{tok}/decline", json={"reason": "TEST wrong amount"})
                ok(r.status == 200 and SM._envelope(pid)["Status"] == "declined", "API: declined -> envelope declined")
                ok(any(m["kind"] == "mail" and m["subject"].startswith("Declined:") and m["to"] == "x@example.com" for m in outbox()), "sender emailed about the decline")
            pid3 = await new([("Quin Q", "quin@example.org")])
            await h.post(U.B + f"/api/web/sign/{pid3}/send", json={})
            r = await h.post(U.B + f"/api/web/sign/{pid3}/remind", json={}); ok(r.status == 200 and (await r.json())["reminded"] == 1, "API: reminder to everyone who hasn't signed")
            r = await h.post(U.B + f"/api/web/sign/{pid3}/remind", json={}); ok(r.status == 429, "API: second reminder within an hour refused")
            r = await h.post(U.B + f"/api/web/sign/{pid3}/void", json={"reason": "TEST cancelled"}); ok(r.status == 200 and SM._envelope(pid3)["Status"] == "voided", "API: cancelled")
            pid4 = await new([("Ray R", "ray@example.org")])
            await h.post(U.B + f"/api/web/sign/{pid4}/send", json={})
            SM._db("UPDATE dbo.SignEnvelopes SET ExpiresAt = DATEADD(day, -1, SYSUTCDATETIME()) WHERE PublicId = ?", (pid4,))
            await SM.run_due()
            ok(SM._envelope(pid4)["Status"] == "expired", "expiry: overdue envelope expired by the reminder pass")
            pid5 = await new([("Sue S", "sue@example.org")])
            r = await h.delete(U.B + f"/api/web/sign/{pid5}"); ok(r.status == 200 and SM._envelope(pid5) is None, "API: draft deleted")
            async with aiohttp.ClientSession(cookies={U.web_auth.SESSION_COOKIE: U.cookie(STAFF2, "Cole")}) as other:
                r = await other.get(U.B + f"/api/web/sign/{pid}"); ok(r.status == 404, "API: another person can't see someone else's document")
            r = await h.get(U.B + "/api/web/sign/certificate"); ok(r.status == 200 and len(await r.read()) > 500, "seal certificate downloads")
    finally:
        proc.terminate()
    print(f"\n{sum(R)}/{len(R)} passed", flush=True)
asyncio.run(main())
