"""Memos on the 8097 test server: company permissions, drafting with blanks, approval numbers, locking, PDF, VIRA Sign handoff, admin."""
import asyncio, io, os, subprocess, types, json, base64
import pymupdf, aiohttp
S = os.environ.get("VIRA_E2E_DIR") or os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(S, "flow.py"), encoding="utf-8").read().split("async def _no_mail")[0]
F = types.ModuleType("F"); exec(src, F.__dict__)
U, ok, R, SM = F.U, F.ok, F.R, F.SM
import memo_module as MM
STAFF, STAFF2 = U.STAFF, F.STAFF2          # STAFF: an ordinary user; STAFF2: an administrator on the test server
B = U.B + "/api/web/memo"
ADM = U.B + "/api/admin/memo/companies"
pm = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 120, 40), 0); pm.clear_with(90)
LOGO = "data:image/png;base64," + base64.b64encode(pm.tobytes("png")).decode()

def text_of(pdf):
    with pymupdf.open(stream=pdf, filetype="pdf") as d:
        return "\n".join(p.get_text() for p in d)

async def main():
    sess = lambda oid, name: aiohttp.ClientSession(cookies={U.web_auth.SESSION_COOKIE: U.cookie(oid, name)})
    async with sess(STAFF, "Sam Staff") as h, sess(STAFF2, "Cole Admin") as a:
        # --- administrators manage the companies
        r = await h.get(ADM); ok(r.status == 403, f"an ordinary user can't see the companies list ({r.status})")
        r = await h.post(ADM, json={"name": "Sneaky TEST", "code": "SNK"}); ok(r.status == 403, "...or add a company")
        r = await a.post(ADM, json={"name": "Acme TEST Ltd", "code": "acme-test", "logo": "data:image/gif;base64,R0lGOD"})
        ok(r.status == 400, "a logo must be PNG or JPEG")
        r = await a.post(ADM, json={"name": "", "code": "X"}); ok(r.status == 400, "a company needs a name")
        r = await a.post(ADM, json={"name": "Acme TEST Ltd", "code": "acme-test", "address": "1 Test Road\nTestville", "footer": "Acme TEST Ltd, registered TEST",
                                    "logo": LOGO, "allowed": []})
        acme = (await r.json()).get("id"); ok(r.status == 200 and acme, "an administrator adds a company with a logo")
        r = await a.post(ADM, json={"name": "Other TEST", "code": "ACMETEST"}); ok(r.status == 409, "two companies can't share a code")
        lst = await (await a.get(ADM)).json()
        c = next(x for x in lst if x["id"] == acme)
        c = {k: v for k, v in c.items() if k != "logo"}     # the page sends a logo only when it's changed
        ok(c["code"] == "ACMETEST" and next(x for x in lst if x["id"] == acme)["logo"] and c["allowed"] == [], "code cleaned to ACMETEST; logo kept; nobody allowed yet")
        seepco = next((x for x in lst if x["code"] == "SEEPCO"), None)
        ok(seepco is not None, "SEEPCO is set up on first start")

        # --- an ordinary user who isn't on any list
        d = await (await h.get(B)).json()
        ok(not d["companies"] or all(x["id"] != acme for x in d["companies"]), "an ordinary user sees no company they aren't allowed for")
        if not d["companies"]:
            r = await h.post(B + "/draft", json={"prompt": "A memo to all staff about the new leave policy"})
            ok(r.status == 403, f"...and can't draft a memo ({r.status})")
        # an administrator may issue for every company
        da = await (await a.get(B)).json()
        ok(any(x["id"] == acme for x in da["companies"]) and da["admin"], "an administrator may issue for every company")

        # --- allow Sam by name
        r = await a.put(f"{ADM}/{acme}", json={**c, "allowed": [{"type": "user", "key": STAFF, "name": "Sam Staff"}]})
        ok(r.status == 200, "the administrator allows Sam for Acme")
        d = await (await h.get(B)).json()
        ok(any(x["id"] == acme for x in d["companies"]), "now Sam sees Acme")
        own_seepco = any(x["code"] == "SEEPCO" for x in d["companies"])
        if not own_seepco:
            r = await h.post(B + "/draft", json={"prompt": "A memo for SEEPCO about the new leave policy"})
            j = await r.json()
            ok(r.status == 403 and "SEEPCO" in j.get("error", "") and "allowed" in j["error"], f"a company Sam isn't allowed for is refused by name ({j.get('error')})")
        r = await h.post(B + "/draft", json={"prompt": "A memo for Nowhere Corp about the new leave policy"})
        j = await r.json(); ok(r.status == 403 and "approved companies" in j.get("error", ""), "a company that isn't on the approved list is refused")

        # --- draft: VIRA leaves blanks for what it wasn't told
        r = await h.post(B + "/draft", json={"prompt": "A memo for Acme to all staff about the new leave policy"})
        m = await r.json(); mid = m.get("id")
        ok(r.status == 200 and m["companyId"] == acme and m["status"] == "draft", f"VIRA drafts the memo for Acme ({r.status})")
        ok(m["blanks"] == ["effective date", "number of days"] and len(m["questions"]) == 2, "the missing facts are marked blanks, with a question each")
        ok(m["fields"]["dept"] == "QA" and m["fields"]["date"] and not m["ref"], "department code from the profile, today's date, no number yet")
        row = MM._one("SELECT Data FROM dbo.Memos WHERE PublicId = ?", (mid,))
        ok("leave policy" not in str(row["Data"]).lower() and "effective date" not in str(row["Data"]), "the memo text is encrypted in the database")
        r = await a.get(f"{B}/{mid}"); ok(r.status == 404, "someone else can't open Sam's memo")
        r = await a.put(f"{B}/{mid}", json={"fields": m["fields"]}); ok(r.status == 404, "...or change it")

        # --- the blanks stop approval
        r = await h.post(f"{B}/{mid}/approve", json={}); j = await r.json()
        ok(r.status == 400 and j.get("blanks") == ["effective date", "number of days"], "it can't be approved while blanks are left")
        r = await h.post(f"{B}/{mid}/revise", json={"instruction": "the policy starts on 1 March 2027"}); j = await r.json()
        ok(r.status == 200 and j["blanks"] == ["number of days"] and "1 March 2027" in j["fields"]["body"], "asking VIRA to change it fills one blank")
        f = {**j["fields"], "body": j["fields"]["body"].replace("[[number of days]]", "25")}
        if seepco and not own_seepco:
            r = await h.put(f"{B}/{mid}", json={"companyId": seepco["id"], "fields": f}); ok(r.status == 403, "Sam can't move the memo to a company he isn't allowed for")
        r = await h.put(f"{B}/{mid}", json={"companyId": acme, "fields": {**f, "dept": ""}}); ok(r.status == 200, "Sam fills in the last blank")
        r = await h.post(f"{B}/{mid}/approve", json={}); j = await r.json()
        ok(r.status == 400 and j.get("missing") == ["dept"], "the department code is needed for the number")
        await h.put(f"{B}/{mid}", json={"companyId": acme, "fields": f})
        r = await h.get(f"{B}/{mid}/pdf"); pdf = await r.read(); t = text_of(pdf)
        ok(r.status == 200 and "DRAFT" in t and "To be given on approval" in t and "Acme TEST Ltd" in t, "the draft PDF is marked DRAFT, with no number")

        # --- approve: numbered, locked
        r = await h.post(f"{B}/{mid}/approve", json={}); j = await r.json()
        ok(r.status == 200 and j["ref"] == "ACMETEST/QA/2026/001", f"approved with the next number ({j.get('ref')})")
        r = await h.put(f"{B}/{mid}", json={"companyId": acme, "fields": {**f, "subject": "changed"}}); ok(r.status == 409, "an approved memo is locked")
        r = await h.post(f"{B}/{mid}/revise", json={"instruction": "make it shorter"}); ok(r.status == 409, "...VIRA can't change it either")
        r = await h.delete(f"{B}/{mid}"); ok(r.status == 409, "...and it can't be deleted")
        r = await h.get(f"{B}/{mid}/pdf"); t = text_of(await r.read())
        ok("DRAFT" not in t and "ACMETEST/QA/2026/001" in t and "25 days" in t and "[" not in t, "the final PDF has the number and no draft mark or blanks")

        # --- send for signature: a VIRA Sign draft with Sam's boxes placed
        r = await h.post(f"{B}/{mid}/sign", json={}); j = await r.json(); env = j.get("envelope")
        ok(r.status == 200 and env, "send for signature makes a VIRA Sign draft")
        e = SM._envelope(env)
        ok(e and e["Status"] == "draft" and e["OwnerOid"].lower() == STAFF and "ACMETEST/QA/2026/001" in e["Title"], "...owned by Sam, titled with the number")
        rec = SM._db("SELECT * FROM dbo.SignRecipients WHERE EnvelopeId = ?", (e["Id"],), fetch=True)
        ok(len(rec) == 1 and (rec[0]["Oid"] or "").lower() == STAFF, "Sam is the first signer")
        flds = SM._db("SELECT * FROM dbo.SignFields WHERE EnvelopeId = ?", (e["Id"],), fetch=True)
        ok(sorted(x["Type"] for x in flds) == ["date", "signature"] and all(x["RecipientId"] == rec[0]["Id"] for x in flds), "a signature box and a date box are placed for him")
        doc = SM._get_file(e["Id"], "doc.d1") if hasattr(SM, "_get_file") else None
        if doc:
            with pymupdf.open(stream=doc, filetype="pdf") as dd:
                sig = next(x for x in flds if x["Type"] == "signature"); pg = dd[sig["Page"]]
                W, H = pg.rect.width, pg.rect.height
                line = pg.search_for("______________________________")
                ok(line and abs(line[0].x0 / W - sig["X"]) < .02 and sig["Y"] < line[0].y0 / H < sig["Y"] + sig["H"] + .01, "the signature box sits on the signature line")
        r = await h.post(f"{B}/{mid}/sign", json={}); ok((await r.json()).get("envelope") == env, "sending again opens the same VIRA Sign draft")
        g = await (await h.get(f"{B}/{mid}")).json(); ok(g["status"] == "sent" and g["signStatus"] == "draft", "the memo shows as sent, its VIRA Sign request still a draft")
        r = await h.get(U.B + f"/api/web/sign/{env}"); ok(r.status == 200, "Sam can open the request in VIRA Sign")

        # --- a new version gets its own number
        r = await h.post(f"{B}/{mid}/version", json={}); j = await r.json(); v2 = j.get("id")
        ok(r.status == 200 and j["version"] == 2, "a new version starts as a copy (version 2)")
        g = await (await h.get(f"{B}/{v2}")).json()
        ok(g["status"] == "draft" and not g["ref"] and g["fields"]["body"] == f["body"], "...a draft with the same text and no number")
        await h.put(f"{B}/{v2}", json={"companyId": acme, "fields": {**g["fields"], "subject": "New leave policy TEST (v2)"}})
        r = await h.post(f"{B}/{v2}/approve", json={}); j = await r.json()
        ok(j.get("ref") == "ACMETEST/QA/2026/002", f"approving it gives the next number ({j.get('ref')})")
        g = await (await h.get(f"{B}/{mid}")).json(); ok(g["ref"] == "ACMETEST/QA/2026/001" and g["status"] == "sent", "the first version stays as it was")

        # --- start from an uploaded file
        import docx as _docx
        dd = _docx.Document(); dd.add_paragraph("All managers must submit their Q1 budgets TEST-UPLOAD to Finance."); dd.add_paragraph("Late budgets won't be included.")
        tb = dd.add_table(rows=1, cols=2); tb.rows[0].cells[0].text = "Owner"; tb.rows[0].cells[1].text = "Head of Finance"
        bio = io.BytesIO(); dd.save(bio)
        async def up(name, data, mime, **extra):
            fd = aiohttp.FormData(); fd.add_field("file", data, filename=name, content_type=mime)
            for k, v in extra.items(): fd.add_field(k, v)
            r = await h.post(B + "/upload", data=fd); return r.status, await r.json()
        st, j = await up("Budget TEST.docx", bio.getvalue(), "application/octet-stream", companyId=str(acme), note="from the CFO")
        ok(st == 200 and "TEST-UPLOAD" in j["fields"]["body"] and "Head of Finance" in j["fields"]["body"] and j["companyId"] == acme, f"a Word file becomes a memo draft with its text ({st})")
        ok(j.get("blanks") == ["deadline date"] and j["status"] == "draft", "...what the file doesn't say is a blank")
        up1 = j["id"]
        pd = pymupdf.open(); pd.new_page().insert_text((72, 90), "Office closed on Friday TEST-PDF for maintenance.", fontsize=12)
        st, j = await up("Closure TEST.pdf", pd.tobytes(), "application/pdf", companyId=str(acme))
        ok(st == 200 and "TEST-PDF" in j["fields"]["body"], "a PDF works too")
        up2 = j["id"]
        st, j = await up("note TEST.txt", "Short TEST-TXT note about the parking rules from now on.".encode(), "text/plain", companyId=str(acme))
        ok(st == 200 and "TEST-TXT" in j["fields"]["body"], "...and a text file")
        up3 = j["id"]
        st, j = await up("pic.png", pm.tobytes("png"), "image/png"); ok(st == 400 and "Word" in j["error"], "a picture is refused with a clear message")
        st, j = await up("empty TEST.pdf", pymupdf.open().tobytes() if False else (lambda d: (d.new_page(), d.tobytes())[1])(pymupdf.open()), "application/pdf")
        ok(st == 400 and "no text" in j["error"], "a PDF with no text (e.g. a scan) is refused")
        st, j = await up("big TEST.txt", b"x" * (10 * 1024 * 1024 + 10), "text/plain"); ok(st == 400 and "too big" in j["error"], "over 10 MB is refused")
        for x in (up1, up2, up3): await h.delete(f"{B}/{x}")

        # --- templates
        tf = {**f, "to": "[[employee name]]", "subject": "Confirmation of appointment TEST", "body": "We confirm [[employee name]] as [[job title]] from [[start date]]."}
        r = await h.post(B + "/draft", json={"prompt": "A memo for Acme to all staff about the new leave policy"}); tm = (await r.json())["id"]
        await h.put(f"{B}/{tm}", json={"companyId": acme, "fields": tf})
        r = await h.post(f"{B}/{tm}/template", json={"name": ""}); ok(r.status == 400, "a template needs a name")
        r = await h.post(f"{B}/{tm}/template", json={"name": "Appointment TEST", "shared": False}); tp = (await r.json()).get("id")
        ok(r.status == 200 and tp, "Sam saves a memo as a personal template")
        r = await h.post(f"{B}/{mid}/template", json={"name": "Leave policy TEST", "shared": True}); ts = (await r.json()).get("id")
        ok(r.status == 200 and ts, "...and an approved memo as a template shared on Acme")
        row = MM._one("SELECT Data FROM dbo.MemoTemplates WHERE PublicId = ?", (tp,))
        ok("employee name" not in str(row["Data"]), "template text is encrypted too")
        d = await (await h.get(B)).json(); mt = {t["id"]: t for t in d["templates"]}
        ok(tp in mt and ts in mt and mt[tp]["blanks"] == ["employee name", "job title", "start date"] and mt[ts]["shared"] and not mt[tp]["shared"],
           "Sam sees both, with the blanks each one asks for")
        DANA = "11111111-2222-3333-4444-777700000004"
        async with sess(DANA, "Dana Delegate") as dn:
            d = await (await dn.get(B)).json(); ok(not d["templates"], "someone not allowed on Acme sees no templates")
            r = await dn.post(f"{B}/templates/{ts}/use", json={}); ok(r.status == 404, "...and can't use the shared one")
            await a.put(f"{ADM}/{acme}", json={**c, "allowed": [{"type": "user", "key": STAFF, "name": "Sam Staff"}, {"type": "user", "key": DANA, "name": "Dana Delegate"}]})
            d = await (await dn.get(B)).json(); ids = {t["id"] for t in d["templates"]}
            ok(ts in ids and tp not in ids, "once allowed on Acme, Dana sees the shared template but not Sam's personal one")
            r = await dn.post(f"{B}/templates/{ts}/use", json={}); j = await r.json()
            ok(r.status == 200 and j["status"] == "draft" and j["companyId"] == acme and not j["ref"] and j["fields"]["body"] == f["body"]
               and j["fields"]["date"] == __import__("datetime").date.today().isoformat(), "Dana starts a draft from it: same text, today's date, no number")
            dm = j["id"]
            r = await dn.put(f"{B}/templates/{ts}", json={"name": "Hijack TEST"}); ok(r.status == 403, "only the maker can rename it")
            r = await dn.delete(f"{B}/templates/{ts}"); ok(r.status == 403, "...or delete it (Dana isn't an administrator)")
            await dn.delete(f"{B}/{dm}")
        r = await h.post(f"{B}/templates/{tp}/use", json={}); j = await r.json()
        ok(j.get("blanks") == ["employee name", "job title", "start date"], "a memo from a template asks for its blanks")
        await h.delete(f"{B}/{j['id']}"); await h.delete(f"{B}/{tm}")
        r = await h.put(f"{B}/templates/{tp}", json={"name": "Appointment letter TEST", "shared": True}); ok(r.status == 200, "Sam renames and shares his template")
        r = await a.delete(f"{B}/templates/{ts}"); ok(r.status == 200, "an administrator can remove a shared template")
        r = await h.delete(f"{B}/templates/{tp}"); ok(r.status == 200, "the maker deletes his own")
        d = await (await h.get(B)).json(); ok(not d["templates"], "both are gone")

        # --- permission by department; losing permission
        r = await a.put(f"{ADM}/{acme}", json={**c, "allowed": [{"type": "department", "key": "qa", "name": "QA"}]})
        d = await (await h.get(B)).json(); ok(any(x["id"] == acme for x in d["companies"]), "allowing Sam's department works too")
        r = await h.post(B + "/draft", json={"prompt": "A memo for Acme to all staff about the new leave policy"}); m3 = (await r.json())["id"]
        await a.put(f"{ADM}/{acme}", json={**c, "allowed": []})
        r = await h.post(f"{B}/{m3}/approve", json={}); ok(r.status == 403, "once taken off the list, Sam can't approve for Acme")
        r = await h.delete(f"{B}/{m3}"); ok(r.status == 200, "a draft can be deleted")
        r = await a.put(f"{ADM}/{acme}", json={**c, "active": False, "allowed": [{"type": "user", "key": STAFF, "name": "Sam Staff"}]})
        d = await (await h.get(B)).json(); ok(not any(x["id"] == acme for x in d["companies"]), "a switched-off company can't be used")
        r = await a.delete(f"{ADM}/{acme}"); ok(r.status == 409, "a company with memos can't be deleted")
        r = await a.post(ADM, json={"name": "Empty TEST", "code": "EMPTYTEST"}); emp = (await r.json())["id"]
        r = await a.delete(f"{ADM}/{emp}"); ok(r.status == 200, "a company without memos can be deleted")
        await a.put(f"{ADM}/{acme}", json={**c, "allowed": [{"type": "user", "key": STAFF, "name": "Sam Staff"}]})
        aud = MM._db("SELECT Action FROM dbo.AccessAudit WHERE Action LIKE 'memo.%' AND Actor IN ('x@example.com', ?, ?)", (STAFF, STAFF2), True)
        acts = {x["Action"] for x in aud}
        ok({"memo.created", "memo.approved", "memo.sent_for_signature", "memo.new_version", "memo.company_saved", "memo.template_saved", "memo.template_deleted"} <= acts, f"the steps are in the audit log ({sorted(acts)})")

    # --- the screens
    r2 = await (await aiohttp.ClientSession(cookies={U.web_auth.SESSION_COOKIE: U.cookie(STAFF, "Sam Staff")}).__aenter__()).post(B + "/draft", json={"prompt": "A memo for Acme to all staff about the new leave policy"})
    draft = (await r2.json())["id"]
    proc = subprocess.Popen([U.EDGE, "--headless=new", "--remote-debugging-port=9399", "--user-data-dir=" + os.path.join(F.D, "edge_sign"), "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        async with aiohttp.ClientSession() as s:
            for _ in range(40):
                try: t = await (await s.get("http://127.0.0.1:9399/json")).json(); break
                except Exception: await asyncio.sleep(0.5)
            async with s.ws_connect(next(x for x in t if x["type"] == "page")["webSocketDebuggerUrl"], max_msg_size=0) as ws:
                await U.cdp(ws, "Emulation.setDeviceMetricsOverride", width=1366, height=900, deviceScaleFactor=1, mobile=False)
                await U.cdp(ws, "Page.enable")
                await U.go(ws, STAFF, "Sam Staff", "/memo")
                ok(await U.until(ws, "document.querySelectorAll('#list > *').length >= 3", 20), "the memo page lists Sam's memos")
                await U.shot(ws, "memo/m1_home.png")
                await F.click(ws, "[data-tab=upload]"); await asyncio.sleep(.4)
                await F.put_file(ws, "#file", "Budget TEST.docx", bio.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
                ok(await U.until(ws, "!document.getElementById('fname').hidden && !document.getElementById('draft').disabled", 5), "upload tab: the chosen file shows and Draft it is ready")
                await U.shot(ws, "memo/m7_upload.png")
                await F.click(ws, "#draft")
                ok(await U.until(ws, "!document.getElementById('ed').hidden && document.getElementById('f_body').value.includes('TEST-UPLOAD')", 20), "drafting from the file opens the editor with its text")
                await F.click(ws, "#savetpl"); await U.until(ws, "!!document.getElementById('tname')", 5)
                await U.js(ws, "document.getElementById('tname').value = 'Budget reminder TEST'; document.getElementById('tshare').checked = true; 1")
                await U.shot(ws, "memo/m8_savetpl.png")
                await F.click(ws, "#tgo"); await U.until(ws, "!document.getElementById('tname')", 10)
                await F.click(ws, "#back"); await U.until(ws, "!document.getElementById('home').hidden", 10)
                await F.click(ws, "[data-tab=tpl]")
                ok(await U.until(ws, "document.querySelectorAll('#tpls .tpl').length === 1 && document.getElementById('tplcnt').textContent === '1'", 10), "the template tab lists the new template")
                await U.shot(ws, "memo/m9_templates.png")
                await F.click(ws, "#tpls .tpl")
                ok(await U.until(ws, "!document.getElementById('ed').hidden && document.getElementById('f_body').value.includes('TEST-UPLOAD')", 15), "clicking a template starts a memo from it")
                await U.go(ws, STAFF, "Sam Staff", f"/memo?id={draft}")
                ok(await U.until(ws, "!!document.getElementById('ed') && !document.getElementById('ed').hidden && document.getElementById('f_subject').value.length > 0", 20), "a draft opens in the editor")
                ok(await U.js(ws, "document.querySelectorAll('#blanks button, #blanks .chip').length") == 2, "the 2 blanks are listed")
                ok(await U.js(ws, "document.getElementById('paper').innerText.includes('Acme TEST Ltd')"), "the page preview shows the company")
                await U.shot(ws, "memo/m2_editor.png")
                await U.go(ws, STAFF, "Sam Staff", f"/memo?id={mid}")
                ok(await U.until(ws, "!!document.getElementById('lockbar') && !document.getElementById('lockbar').hidden", 20), "an approved memo opens locked")
                ok(await U.js(ws, "document.getElementById('f_subject').disabled || document.getElementById('f_subject').readOnly"), "...its fields can't be typed in")
                await U.shot(ws, "memo/m3_locked.png")
                await U.go(ws, STAFF, "Sam Staff", f"/sign?edit={env}")
                ok(await U.until(ws, "[...document.querySelectorAll('input')].some(i => i.value.includes('ACMETEST/QA/2026/001'))", 20), "/sign?edit opens the memo's VIRA Sign draft")
                await U.shot(ws, "memo/m4_sign.png")
                await U.go(ws, STAFF2, "Cole Admin", "/admin/memo-companies")
                ok(await U.until(ws, "document.body.innerText.includes('Acme TEST Ltd') && document.body.innerText.includes('SEEPCO')", 20), "the admin page lists the companies")
                await U.shot(ws, "memo/m5_admin.png")
                await U.go(ws, STAFF, "Sam Staff", "/admin/memo-companies")
                await asyncio.sleep(2)
                ok(not await U.js(ws, "document.body.innerText.includes('Acme TEST Ltd')"), "an ordinary user can't open the admin page")
    finally:
        proc.terminate()
    print(f"\n{sum(R)}/{len(R)} passed")

asyncio.run(main())
