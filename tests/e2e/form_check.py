import asyncio, os, subprocess, types, json, base64
import pymupdf
S = os.environ.get("VIRA_E2E_DIR") or os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(S, "flow.py"), encoding="utf-8").read().split("async def _no_mail")[0]
F = types.ModuleType("F"); exec(src, F.__dict__)
U, ok, R, SM = F.U, F.ok, F.R, F.SM
STAFF2, DANA = F.STAFF2, "11111111-2222-3333-4444-777700000004"
pm = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 60, 20), 0); pm.clear_with(200)
SIG = "data:image/png;base64," + base64.b64encode(pm.tobytes("png")).decode()
COLE, DANA_E = "colleague@example.com", "dana@example.com"
mails = lambda to, start="": [m for m in F.outbox() if m["kind"] == "mail" and m["to"] == to and m["subject"].startswith(start)]

def text_of(pdf):
    with pymupdf.open(stream=pdf, filetype="pdf") as d:
        return "\n".join(p.get_text() for p in d)

async def sign(oid, name, tok):
    import aiohttp
    async with aiohttp.ClientSession(cookies={U.web_auth.SESSION_COOKIE: U.cookie(oid, name)}) as c:
        st = await (await c.get(U.B + f"/api/sign/r/{tok}")).json()
        if not st.get("consented"): await c.post(U.B + f"/api/sign/r/{tok}/consent", json={})
        r = await c.post(U.B + f"/api/sign/r/{tok}/finish", json={"values": {str(f["id"]): SIG for f in st.get("fields", [])}})
        return r.status, st

ME_FIELDS = [{"recipient": "me", "type": "text", "page": 0, "x": .1, "y": .2, "w": .4, "h": .03, "label": "Candidate name"},
             {"recipient": "me", "type": "date", "page": 0, "x": .1, "y": .25, "w": .25, "h": .03, "label": "Start date"},
             {"recipient": "me", "type": "list", "page": 0, "x": .1, "y": .3, "w": .25, "h": .03, "label": "Department", "options": ["Finance", "HR", "Finance"]},
             {"recipient": "me", "type": "checkbox", "page": 0, "x": .1, "y": .35, "w": .02, "h": .015, "label": "Car allowance", "required": False}]

async def main():
    import aiohttp
    open(F.OUT, "w").close()
    as_ = lambda oid, name: aiohttp.ClientSession(cookies={U.web_auth.SESSION_COOKIE: U.cookie(oid, name)})
    async with as_(U.STAFF, "Sam Staff") as h:
        # --- a template straight from a document
        fd = aiohttp.FormData(); fd.add_field("file", F.PDF, filename="Offer TEST.pdf", content_type="application/pdf")
        wid = (await (await h.post(U.B + "/api/web/sign/upload?template=1", data=fd)).json())["id"]
        ok(SM._envelope(wid)["Status"] == "template", "uploading for a new template makes a template working copy")
        lst = await (await h.get(U.B + "/api/web/sign")).json()
        ok(not any(e["id"] == wid for e in lst["mine"]), "...which isn't listed with your requests")
        roles = [{"key": "k0", "name": "", "email": "", "role": "signer", "order": 1, "roleLabel": "Employee"},
                 {"key": "k1", "name": "Dana Delegate", "email": DANA_E, "role": "signer", "order": 2, "roleLabel": "HR manager"}]
        sigs = [{"recipient": "k0", "type": "signature", "page": 1, "x": .1, "y": .8, "w": .25, "h": .06},
                {"recipient": "k1", "type": "signature", "page": 1, "x": .55, "y": .8, "w": .25, "h": .06}]
        body = {"title": "Offer TEST", "sequential": True, "recipients": roles, "fields": sigs + ME_FIELDS}
        r = await h.put(U.B + f"/api/web/sign/{wid}", json={**body, "recipients": [roles[0], {**roles[1], "roleLabel": "employee"}]})
        ok(r.status == 400, "two roles can't share a name")
        r = await h.put(U.B + f"/api/web/sign/{wid}", json={**body, "fields": sigs + [{**ME_FIELDS[0], "type": "signature"}]})
        ok(r.status == 400, "the sender can't have a signature box")
        r = await h.put(U.B + f"/api/web/sign/{wid}", json={**body, "fields": sigs + [{**ME_FIELDS[2], "recipient": "k0"}]})
        ok(r.status == 400, "a dropdown is only for the sender")
        r = await h.put(U.B + f"/api/web/sign/{wid}", json=body)
        ok(r.status == 200, f"roles without people save in a template ({r.status} {await r.text()})")
        d = await (await h.get(U.B + f"/api/web/sign/{wid}")).json()
        me = [f for f in d["fields"] if f["recipient"] == 0]
        ok(len(me) == 4 and next(f for f in me if f["type"] == "list")["options"] == ["Finance", "HR"], "4 sender boxes; dropdown choices kept, without repeats")
        r = await h.post(U.B + f"/api/web/sign/{wid}/send", json={})
        ok(r.status == 409, "a template working copy can't be sent")
        rid = {x["roleLabel"]: x["id"] for x in d["recipients"]}
        r = await h.post(U.B + f"/api/web/sign/{wid}/template", json={"name": "Form TEST template", "shared": False,
                                                                       "roles": [{"id": rid["Employee"], "label": "Employee"}, {"id": rid["HR manager"], "label": "HR manager", "keep": True}]})
        x = await r.json(); tid = x.get("id")
        ok(r.status == 200 and not x["updated"] and SM._envelope(wid) is None, "saved as a template; the working copy is gone")
        t = next(t for t in await (await h.get(U.B + "/api/web/sign/templates")).json() if t["id"] == tid)
        ok([f["label"] for f in t["form"]] == ["Candidate name", "Start date", "Department", "Car allowance"], f"the template lists its form ({t['form']})")
        ok([(r_["label"], r_["fixed"]) for r_ in t["roles"]] == [("Employee", ""), ("HR manager", "Dana Delegate")], "roles: Employee open, HR manager always Dana")

        # --- use it: fill in the form, send
        pid = (await (await h.post(U.B + f"/api/web/sign/templates/{tid}/use", json={})).json())["id"]
        d = await (await h.get(U.B + f"/api/web/sign/{pid}")).json()
        me = [f for f in d["fields"] if f["recipient"] == 0]
        ok(len(me) == 4 and all(f.get("value") is None for f in me) and d["status"] == "draft", "a draft from it has the form, empty")
        people = [{"key": "r" + str(p["id"]), "name": p["name"] or "Cole Colleague", "email": p["email"] or COLE, "role": p["role"],
                   "order": p["order"], "roleLabel": p["roleLabel"]} for p in d["recipients"]]
        def fields_with(values):
            out = []
            for f in d["fields"]:
                g = {k: f[k] for k in ("type", "page", "x", "y", "w", "h", "required", "label")}
                g["recipient"] = "me" if f["recipient"] == 0 else "r" + str(f["recipient"])
                if f.get("options"): g["options"] = f["options"]
                if f["recipient"] == 0: g["value"] = values.get(f["label"], "")
                out.append(g)
            return out
        save = lambda values: h.put(U.B + f"/api/web/sign/{pid}", json={"title": d["title"], "sequential": True, "recipients": people, "fields": fields_with(values)})
        ok((await save({"Start date": "1st of March"})).status == 400, "a date must be a date")
        ok((await save({"Department": "Legal"})).status == 400, "a dropdown answer must be one of its choices")
        ok((await save({"Department": "Finance"})).status == 200, "save with part of the form filled")
        r = await h.post(U.B + f"/api/web/sign/{pid}/send", json={})
        x = await r.json()
        ok(r.status == 400 and x.get("form") and "Candidate name" in x["error"] and "Start date" in x["error"], f"can't send with required answers missing ({x})")
        ANS = {"Candidate name": "Ada Obi TEST", "Start date": "2027-03-01", "Department": "Finance", "Car allowance": "true"}
        ok((await save(ANS)).status == 200, "fill in the whole form")
        d2 = await (await h.get(U.B + f"/api/web/sign/{pid}")).json()
        ok({f["label"]: f["value"] for f in d2["fields"] if f["recipient"] == 0} == ANS, "the sender sees their answers back")
        env = SM._envelope(pid)
        raw = SM._db("SELECT Value FROM dbo.SignFields WHERE EnvelopeId = ? AND RecipientId = 0 AND Type = 'text'", (env["Id"],), fetch=True)[0]["Value"]
        ok(raw != "Ada Obi TEST", "answers are encrypted in the database")
        r = await h.post(U.B + f"/api/web/sign/{pid}/send", json={})
        ok(r.status == 200, "sends once the form is filled in")
        filled = SM._get_file(env["Id"], "filled")
        txt = text_of(filled) if filled else ""
        ok("Ada Obi TEST" in txt and "01 Mar 2027" in txt and "Finance" in txt, "the copy signers see has the answers printed on it")

    # --- the signer: sees the answers on the page, can't change them
    tok = F.link_for(COLE)
    async with as_(STAFF2, "Cole Colleague") as c:
        st = await (await c.get(U.B + f"/api/sign/r/{tok}")).json()
        if not st.get("consented"): await c.post(U.B + f"/api/sign/r/{tok}/consent", json={})
        st = await (await c.get(U.B + f"/api/sign/r/{tok}")).json()
        ok([f["type"] for f in st["fields"]] == ["signature"], "Cole's own boxes only (none of the sender's)")
        page_signer = await (await c.get(U.B + f"/api/sign/r/{tok}/page/0")).read()
    async with as_(U.STAFF, "Sam Staff") as h:
        page_owner = await (await h.get(U.B + f"/api/web/sign/{pid}/page/0")).read()
    ok(page_signer[:4] == b"\x89PNG" and page_signer != page_owner, "the signer's page image includes the answers")
    env = SM._envelope(pid)
    name_id = SM._db("SELECT Id FROM dbo.SignFields WHERE EnvelopeId = ? AND RecipientId = 0 AND Type = 'text'", (env["Id"],), fetch=True)[0]["Id"]
    async with as_(STAFF2, "Cole Colleague") as c:
        r = await c.post(U.B + f"/api/sign/r/{tok}/finish", json={"values": {str(st["fields"][0]["id"]): SIG, str(name_id): "Hacked TEST"}})
        ok(r.status == 200, "Cole signs (and tries to change the candidate's name)")
    txt = [SM._dec(x["Value"], "Value") for x in SM._db("SELECT Value FROM dbo.SignFields WHERE EnvelopeId = ? AND RecipientId = 0 AND Type = 'text'", (env["Id"],), fetch=True)]
    ok(txt == ["Ada Obi TEST"], "a signer can't change the sender's answers")
    async with as_(U.STAFF, "Sam Staff") as h:
        r = await h.get(U.B + f"/api/web/sign/{pid}/preview")
        ok(r.status == 200 and "Ada Obi TEST" in text_of(await r.read()), "the preview has the answers")
    for _ in range(20):
        if F.link_for(DANA_E): break
        await asyncio.sleep(0.5)
    st_, _ = await sign(DANA, "Dana Delegate", F.link_for(DANA_E))
    ok(st_ == 200, "Dana (HR manager) signs")
    for _ in range(40):
        if SM._envelope(pid)["Status"] == "completed": break
        await asyncio.sleep(0.5)
    env = SM._envelope(pid)
    signed = SM._get_file(env["Id"], "signed")
    t2 = text_of(signed) if signed else ""
    ok(env["Status"] == "completed" and "Ada Obi TEST" in t2 and "01 Mar 2027" in t2 and t2.count("Ada Obi TEST") == 1,
       "the signed, sealed copy has the answers (printed once)")

    # --- change the template itself
    async with as_(STAFF2, "Cole Colleague") as c:
        ok((await c.post(U.B + f"/api/web/sign/templates/{tid}/edit", json={})).status == 404, "only its owner can edit a template")
    async with as_(U.STAFF, "Sam Staff") as h:
        eid = (await (await h.post(U.B + f"/api/web/sign/templates/{tid}/edit", json={})).json())["id"]
        d = await (await h.get(U.B + f"/api/web/sign/{eid}")).json()
        ok(d["status"] == "template" and d["template"]["id"] == tid and len(d["fields"]) == 6, "Edit opens a working copy of the template")
        people = [{"key": "r" + str(p["id"]), "name": p["name"], "email": p["email"], "role": p["role"], "order": p["order"],
                   "roleLabel": "Candidate" if p["roleLabel"] == "Employee" else p["roleLabel"]} for p in d["recipients"]]
        flds = []
        for f in d["fields"]:
            if f["label"] == "Car allowance": continue
            g = {k: f[k] for k in ("type", "page", "x", "y", "w", "h", "required", "label")}
            g["recipient"] = "me" if f["recipient"] == 0 else "r" + str(f["recipient"])
            if f.get("options"): g["options"] = f["options"] + ["Operations"]
            flds.append(g)
        ok((await h.put(U.B + f"/api/web/sign/{eid}", json={"title": "Offer v2 TEST", "sequential": True, "recipients": people, "fields": flds})).status == 200, "change roles and boxes")
        r = await h.post(U.B + f"/api/web/sign/{eid}/template", json={"name": "Form TEST template v2", "roles": [{"id": int(p["key"][1:]), "label": p["roleLabel"], "keep": bool(p["email"])} for p in people]})
        x = await r.json()
        ok(r.status == 200 and x["id"] == tid and x["updated"] and SM._envelope(eid) is None, "saved back into the same template")
        t = next(t for t in await (await h.get(U.B + "/api/web/sign/templates")).json() if t["id"] == tid)
        ok(t["name"] == "Form TEST template v2" and t["title"] == "Offer v2 TEST" and [r_["label"] for r_ in t["roles"]] == ["Candidate", "HR manager"]
           and len(t["form"]) == 3 and t["usedCount"] == 1, f"template updated, use count kept ({t['usedCount']})")
        tf = SM._db("SELECT Options FROM dbo.SignTemplateFields WHERE Options IS NOT NULL AND TemplateId = (SELECT Id FROM dbo.SignTemplates WHERE PublicId = ?)", (tid,), fetch=True)
        ok(json.loads(tf[0]["Options"]) == ["Finance", "HR", "Operations"], "dropdown choices updated")
        eid2 = (await (await h.post(U.B + f"/api/web/sign/templates/{tid}/edit", json={})).json())["id"]
        ok((await h.delete(U.B + f"/api/web/sign/{eid2}")).status == 200 and SM._envelope(eid2) is None, "closing the editor without saving drops the working copy")

    # --- the screens
    proc = subprocess.Popen([U.EDGE, "--headless=new", "--remote-debugging-port=9399", "--user-data-dir=" + os.path.join(F.D, "edge_sign"), "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        async with aiohttp.ClientSession() as s:
            for _ in range(40):
                try: t = await (await s.get("http://127.0.0.1:9399/json")).json(); break
                except Exception: await asyncio.sleep(0.5)
            async with s.ws_connect(next(x for x in t if x["type"] == "page")["webSocketDebuggerUrl"], max_msg_size=0) as ws:
                await U.cdp(ws, "Emulation.setDeviceMetricsOverride", width=1366, height=900, deviceScaleFactor=1, mobile=False)
                await U.cdp(ws, "Page.enable")
                await U.go(ws, U.STAFF, "Sam Staff", "/sign?tab=templates")
                await U.until(ws, "!!document.getElementById('tplnew')", 30)
                await U.shot(ws, "sign/90_templates_new.png")
                await F.click(ws, "#tplnew"); await U.until(ws, "!document.getElementById('wiz').hidden && !!document.getElementById('pick')", 10)
                ok(await U.js(ws, "!document.getElementById('tplbar').hidden && document.getElementById('steps').innerText.includes('Roles')"), "New template opens the template editor")
                await F.put_file(ws, "#pick", "Contract TEST.pdf", F.PDF, "application/pdf")
                await U.until(ws, "!!document.querySelector('#docs .doc')", 30)
                await F.click(ws, "#next"); await U.until(ws, "!!document.querySelector('#people .lb')", 10)
                await U.js(ws, """(() => { const set = (e, v) => { e.value = v; e.dispatchEvent(new Event('input')); };
                    set(document.querySelector('#people .lb'), 'Contractor'); document.getElementById('addp').click();
                    const rows = document.querySelectorAll('#people .person'); set(rows[1].querySelector('.lb'), 'Line manager');
                    set(rows[1].querySelector('.nm'), 'Cole Colleague'); set(rows[1].querySelector('.em'), 'colleague@example.com'); return 1; })()""")
                await U.shot(ws, "sign/91_roles.png")
                await F.click(ws, "#next"); await U.until(ws, "!!document.getElementById('place')", 20)
                await F.click(ws, "#plall"); await asyncio.sleep(0.3)
                await U.js(ws, "(() => { document.querySelector('.signer.me').click(); return 1; })()")
                tools = await U.js(ws, "[...document.querySelectorAll('#tools .tool')].map(t => t.innerText.trim().split('\\n').pop())")
                ok(tools == ["Date", "Text", "Checkbox", "Dropdown"] or sorted(tools) == ["Checkbox", "Date", "Dropdown", "Text"], f"the sender's tools ({tools})")
                await U.js(ws, "(() => { [...document.querySelectorAll('#tools .tool')].find(t => t.dataset.type === 'text').click(); return 1; })()")
                await asyncio.sleep(0.3)
                await F.click(ws, "#next"); await asyncio.sleep(0.5)
                err = await U.js(ws, "document.getElementById('fmsg').innerText")
                ok("Give each box you fill in a name" in err, f"a sender box needs a question ({err!r})")
                await F.setv(ws, "#slab", "Day rate")
                await U.js(ws, "(() => { [...document.querySelectorAll('#tools .tool')].find(t => t.dataset.type === 'list').click(); return 1; })()")
                await asyncio.sleep(0.3)
                await F.setv(ws, "#slab", "Location")
                await F.setv(ws, "#sopt", "Lagos\nAbuja\nLondon")
                await U.shot(ws, "sign/92_sender_box.png")
                await F.click(ws, "#next"); await U.until(ws, "!!document.getElementById('tname')", 10)
                await F.setv(ws, "#tname", "Contractor TEST")
                await U.shot(ws, "sign/93_save_template.png")
                await F.click(ws, "#next"); await U.until(ws, "document.getElementById('wiz').hidden && [...document.querySelectorAll('#list .tname')].some(e => e.textContent === 'Contractor TEST')", 20)
                card = await U.js(ws, "[...document.querySelectorAll('#list .tpl')].find(c => c.innerText.includes('Contractor TEST')).innerText")
                ok("2 to fill in" in card and "Line manager" in card, f"the new template's card shows its roles and form")
                await U.shot(ws, "sign/94_card.png")
                # use it: the Fill in step
                await U.js(ws, "(() => { [...document.querySelectorAll('#list .tpl')].find(c => c.innerText.includes('Contractor TEST')).querySelector('[data-use]').click(); return 1; })()")
                await U.until(ws, "!!document.getElementById('people')", 20)
                ok(await U.js(ws, "document.getElementById('steps').innerText.includes('Fill in')"), "a request from it has a Fill in step")
                await U.js(ws, """(() => { const set = (e, v) => { e.value = v; e.dispatchEvent(new Event('input')); }; const r = document.querySelector('.person');
                    set(r.querySelector('.nm'), 'Dana Delegate'); set(r.querySelector('.em'), 'dana@example.com'); return 1; })()""")
                await F.click(ws, "#next"); await U.until(ws, "!!document.getElementById('place')", 20)
                await F.click(ws, "#next"); await U.until(ws, "!!document.getElementById('form')", 10)
                await F.click(ws, "#next"); await asyncio.sleep(0.5)
                ok("Fill in" in await U.js(ws, "document.getElementById('fmsg').innerText") and await U.js(ws, "!!document.querySelector('.q.miss')"), "required answers are pointed out")
                await U.js(ws, """(() => { const q = [...document.querySelectorAll('#form .q')]; const i = q.find(x => x.innerText.includes('Day rate')).querySelector('input');
                    i.value = '450 GBP TEST'; i.dispatchEvent(new Event('input')); const s = q.find(x => x.innerText.includes('Location')).querySelector('select');
                    s.value = 'Abuja'; s.dispatchEvent(new Event('change')); return 1; })()""")
                await U.shot(ws, "sign/95_fill_in.png")
                await F.click(ws, "#next"); await U.until(ws, "!!document.getElementById('editform')", 10)
                ans = await U.js(ws, "document.querySelector('.answers').innerText")
                ok("450 GBP TEST" in ans and "Abuja" in ans, "Review shows the answers")
                await U.shot(ws, "sign/96_review.png")
                newpid = await U.js(ws, "W.env.id")
                await F.click(ws, "#next"); await U.until(ws, "document.getElementById('wiz').hidden", 20)
                e = SM._envelope(newpid)
                ok(e["Status"] == "sent" and "450 GBP TEST" in text_of(SM._get_file(e["Id"], "filled")), "sent with the answers on the document")
                # the signer's screen
                tok = F.link_for(DANA_E)
                await U.go(ws, DANA, "Dana Delegate", f"/sign/do/{tok}")
                await U.until(ws, "!!document.getElementById('ok')", 30)
                await U.js(ws, "(() => { const c = document.getElementById('ok'); c.checked = true; c.dispatchEvent(new Event('change')); document.getElementById('go').click(); return 1; })()")
                await U.until(ws, "!!document.querySelector('.pg img')", 30)
                await U.until(ws, "[...document.querySelectorAll('.pg img')].slice(0,1).every(i => i.complete && i.naturalWidth > 0)", 20); await asyncio.sleep(0.5)
                await U.shot(ws, "sign/97_signer_sees.png")
                ok(True, "signer page screenshot taken")
    finally:
        proc.terminate()
    print(f"{sum(R)}/{len(R)} passed")
asyncio.run(main())
