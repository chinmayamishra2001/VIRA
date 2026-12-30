"""Company seal boxes in VIRA Sign, the envelope id kept out of the signed PDF, preview/download links that redirect,
and the memo logo choice. On the 8097 test server, made-up people only."""
import asyncio, os, subprocess, types, json, base64, re
import pymupdf, aiohttp
S = os.environ.get("VIRA_E2E_DIR") or os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(S, "form_check.py"), encoding="utf-8").read().split("ME_FIELDS = ")[0]
X = types.ModuleType("X"); exec(src, X.__dict__)
F, U, ok, R, SM = X.F, X.U, X.ok, X.R, X.SM
STAFF, STAFF2, COLE = U.STAFF, X.STAFF2, X.COLE
ADM = U.B + "/api/admin/memo/companies"
pm = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 90, 30), 0); pm.clear_with(40)
LOGO = "data:image/png;base64," + base64.b64encode(pm.tobytes("png")).decode()

async def main():
    open(F.OUT, "w").close()
    sess = lambda oid, name: aiohttp.ClientSession(cookies={U.web_auth.SESSION_COOKIE: U.cookie(oid, name)})
    async with sess(STAFF, "Sam Staff") as h, sess(STAFF2, "Cole Admin") as a:
        r = await h.get(U.B + "/api/web/sign/seals"); ok((await r.json())["seals"] == [], "nobody on a company's list has no seals to place")
        acme = (await (await a.post(ADM, json={"name": "Acme TEST Ltd", "code": "ACMETEST", "allowed": [{"type": "user", "key": STAFF, "name": "Sam Staff"}]})).json())["id"]
        seals = (await (await h.get(U.B + "/api/web/sign/seals")).json())["seals"]
        ok(seals == ["Acme TEST Ltd"], f"once allowed on Acme, Sam can place Acme's seal ({seals})")
        fd = aiohttp.FormData(); fd.add_field("file", F.PDF, filename="Seal TEST.pdf", content_type="application/pdf")
        pid = (await (await h.post(U.B + "/api/web/sign/upload", data=fd)).json())["id"]
        people = [{"key": "k1", "name": "Cole Colleague", "email": COLE, "role": "signer", "order": 1}]
        sig = {"recipient": "k1", "type": "signature", "page": 1, "x": .1, "y": .8, "w": .25, "h": .06}
        seal = {"recipient": "k1", "type": "seal", "page": 1, "x": .6, "y": .72, "w": .17, "h": .12, "options": ["Acme TEST Ltd"]}
        body = {"title": "Seal TEST", "recipients": people, "fields": [sig, seal]}
        r = await h.put(U.B + f"/api/web/sign/{pid}", json={**body, "fields": [sig, {**seal, "options": ["SEEPCO"]}]})
        ok(r.status == 400 and "allowed" in (await r.json())["error"], "Sam can't place the seal of a company he isn't allowed for")
        r = await h.put(U.B + f"/api/web/sign/{pid}", json={**body, "fields": [sig, {**seal, "recipient": "me"}]})
        ok(r.status == 400, "the sender can't fill a seal in before sending")
        r = await h.put(U.B + f"/api/web/sign/{pid}", json=body); ok(r.status == 200, f"a seal box for Cole saves ({r.status})")
        d = await (await h.get(U.B + f"/api/web/sign/{pid}")).json()
        sf = next(f for f in d["fields"] if f["type"] == "seal"); ok(sf["options"] == ["Acme TEST Ltd"], "the seal box keeps its company")
        # taken off the list before sending: refused
        await a.put(f"{ADM}/{acme}", json={"name": "Acme TEST Ltd", "code": "ACMETEST", "allowed": []})
        r = await h.post(U.B + f"/api/web/sign/{pid}/send", json={}); ok(r.status == 403, "if Sam loses Acme before sending, the seal stops the send")
        await a.put(f"{ADM}/{acme}", json={"name": "Acme TEST Ltd", "code": "ACMETEST", "allowed": [{"type": "user", "key": STAFF, "name": "Sam Staff"}]})
        r = await h.post(U.B + f"/api/web/sign/{pid}/send", json={}); ok(r.status == 200, "sent")
        tok = F.link_for(COLE)
        async with sess(STAFF2, "Cole Colleague") as c:
            r = await c.get(U.B + f"/api/sign/r/{tok}/download", allow_redirects=False)
            ok(r.status == 302 and r.headers["Location"] == f"/sign/do/{tok}", "the download link before it's finished goes to the signing page, not an error")
            st = await (await c.get(U.B + f"/api/sign/r/{tok}")).json()
            ok(any(f["type"] == "seal" and f.get("options") == ["Acme TEST Ltd"] for f in st["fields"]), "Cole's signing page knows the seal")
        status, _ = await X.sign(STAFF2, "Cole Colleague", tok); ok(status == 200, "Cole signs (the seal needs nothing from him)")
        for _ in range(40):
            if SM._envelope(pid)["Status"] == "completed": break
            await asyncio.sleep(.5)
        e = SM._envelope(pid); signed = SM._get_file(e["Id"], "signed")
        t = X.text_of(signed)
        ok(e["Status"] == "completed", "everyone has signed")
        with pymupdf.open(stream=signed, filetype="pdf") as dd:
            p2 = dd[1].get_text(); words = "".join(dd[1].get_text().split())
            ok("OFFICIALSEAL" in words.replace("*", "") and "SEAL" in words and "ACMETESTLTD" in words, "the signed PDF has Acme's seal stamped on page 2, where it was placed")
            cert = dd[-1].get_text() if "Certificate of completion" in dd[-1].get_text() else "\n".join(dd[i].get_text() for i in range(2, dd.page_count))
            meta = dd.metadata
        ok(pid not in t and pid not in json.dumps(meta), "the envelope id is nowhere in the signed PDF (text or properties)")
        ok("Certificate of completion" in cert and "Acme TEST Ltd (applied when signing)" in cert, "the certificate says which seal was applied")
        async with sess(STAFF2, "Cole Colleague") as c:
            r = await c.get(U.B + f"/api/sign/r/{tok}/preview"); data = await r.read()
            ok(r.status == 200 and data == signed and r.headers["Content-Disposition"].startswith("inline"), "the preview link after everyone signed opens the signed copy")
        lst = await (await a.get(U.B + "/api/web/sign")).json(); ok(lst.get("admin") is True, "the admin flag is there for the envelope id")
        lst = await (await h.get(U.B + "/api/web/sign")).json(); ok(not lst.get("admin"), "...and not for Sam")

        # --- memo logo
        r = await h.post(U.B + "/api/web/memo/draft", json={"prompt": "A memo for Acme to all staff about the new leave policy"}); m = await r.json(); mid = m["id"]
        ok(m["fields"]["logo"] == "company" and not m["customLogo"], "a memo starts with its company's logo")
        r = await h.put(U.B + f"/api/web/memo/{mid}/logo", json={"logo": "data:image/gif;base64,R0lGOD"}); ok(r.status == 400, "a logo must be PNG or JPEG")
        r = await h.put(U.B + f"/api/web/memo/{mid}/logo", json={"logo": LOGO}); ok(r.status == 200, "Sam uploads his own logo")
        g = await (await h.get(U.B + f"/api/web/memo/{mid}")).json(); ok(g["fields"]["logo"] == "custom" and g["customLogo"], "...and it's chosen")
        r = await h.get(U.B + f"/api/web/memo/{mid}/logo"); ok(r.status == 200 and (await r.read()) == base64.b64decode(LOGO.split(",")[1]), "his logo is served back")
        r = await a.get(U.B + f"/api/web/memo/{mid}/logo"); ok(r.status == 404, "...only to him")
        def imgs(pdf):
            with pymupdf.open(stream=pdf, filetype="pdf") as dd:
                return [dd.extract_image(x[0])["width"] for x in dd[0].get_images()]
        pdf = await (await h.get(U.B + f"/api/web/memo/{mid}/pdf")).read(); ok(imgs(pdf) == [90], f"the PDF uses his logo ({imgs(pdf)})")
        r = await h.get(U.B + "/api/web/memo/seepco-logo"); seep = await r.read(); ok(r.status == 200 and seep[:2] == b"\xff\xd8", "the SEEPCO logo is available to memo users")
        f = {**g["fields"], "logo": "seepco"}
        await h.put(U.B + f"/api/web/memo/{mid}", json={"companyId": acme, "fields": f})
        pdf = await (await h.get(U.B + f"/api/web/memo/{mid}/pdf")).read()
        ok(len(imgs(pdf)) == 1 and imgs(pdf)[0] > 200, f"choosing SEEPCO puts SEEPCO's logo on an Acme memo ({imgs(pdf)})")
        await h.put(U.B + f"/api/web/memo/{mid}", json={"companyId": acme, "fields": {**f, "logo": "none"}})
        pdf = await (await h.get(U.B + f"/api/web/memo/{mid}/pdf")).read(); ok(imgs(pdf) == [], "no logo at all works too")
        await h.put(U.B + f"/api/web/memo/{mid}", json={"companyId": acme, "fields": {**f, "logo": "custom", "body": "Leave from 1 March 2027 TEST."}})
        await h.post(U.B + f"/api/web/memo/{mid}/approve", json={})
        r = await h.put(U.B + f"/api/web/memo/{mid}/logo", json={"logo": LOGO}); ok(r.status == 409, "an approved memo's logo is locked")
        v = await (await h.post(U.B + f"/api/web/memo/{mid}/version", json={})).json()
        g2 = await (await h.get(U.B + f"/api/web/memo/{v['id']}")).json(); ok(g2["customLogo"] and g2["fields"]["logo"] == "custom", "a new version keeps the uploaded logo")
        tp = (await (await h.post(U.B + f"/api/web/memo/{mid}/template", json={"name": "Logo TEST", "shared": False})).json())["id"]
        n = await (await h.post(U.B + f"/api/web/memo/templates/{tp}/use", json={})).json()
        ok(n["customLogo"] and n["fields"]["logo"] == "custom", "...and so does a memo from a template made from it")
        sp = await (await h.post(U.B + f"/api/web/memo/{mid}/sign", json={})).json()
        env = SM._envelope(sp["envelope"]); ok(imgs(SM._get_file(env["Id"], "doc.d1")) == [90], "the memo sent to VIRA Sign carries the chosen logo")

    # --- screens: the seal box in the editor and on the signing page, the memo logo picker
    async with sess(STAFF, "Sam Staff") as h:
        fd = aiohttp.FormData(); fd.add_field("file", F.PDF, filename="Seal screen TEST.pdf", content_type="application/pdf")
        p2 = (await (await h.post(U.B + "/api/web/sign/upload", data=fd)).json())["id"]
        await h.put(U.B + f"/api/web/sign/{p2}", json={"title": "Seal screen TEST", "recipients": people, "fields": [{**sig, "page": 0}, {**seal, "page": 0, "y": .15}]})
    proc = subprocess.Popen([U.EDGE, "--headless=new", "--remote-debugging-port=9399", "--user-data-dir=" + os.path.join(F.D, "edge_sign"), "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        async with aiohttp.ClientSession() as s:
            for _ in range(40):
                try: t = await (await s.get("http://127.0.0.1:9399/json")).json(); break
                except Exception: await asyncio.sleep(0.5)
            async with s.ws_connect(next(x for x in t if x["type"] == "page")["webSocketDebuggerUrl"], max_msg_size=0) as ws:
                await U.cdp(ws, "Emulation.setDeviceMetricsOverride", width=1366, height=900, deviceScaleFactor=1, mobile=False)
                await U.cdp(ws, "Page.enable")
                await U.go(ws, STAFF, "Sam Staff", f"/sign?edit={p2}")
                await U.until(ws, "!!document.getElementById('next') && document.body.innerText.includes('Cole Colleague')", 30); await asyncio.sleep(.8)
                await F.click(ws, "#next")
                ok(await U.until(ws, "!!document.querySelector('.fld .sealsvg')", 30), "the editor shows the seal box as a seal")
                ok(await U.until(ws, "[...document.querySelectorAll('#tools .tool')].some(t => t.dataset.type === 'seal')", 10), "...and has a Company seal tool")
                await U.js(ws, "document.querySelector('.fld .sealsvg').closest('.fld').dispatchEvent(new PointerEvent('pointerdown', {bubbles: true})); document.querySelector('.fld .sealsvg').closest('.fld').dispatchEvent(new PointerEvent('pointerup', {bubbles: true})); 1")
                await asyncio.sleep(.6)
                await U.shot(ws, "memo/s1_seal_editor.png")
                await U.go(ws, STAFF, "Sam Staff", f"/memo?id={mid}")
                await U.until(ws, "!!document.getElementById('lgs')", 20); await asyncio.sleep(1)
                ok(await U.js(ws, "document.querySelector('#lgs .on').dataset.lg") == "custom", "the memo editor shows the logo choice")
                await U.shot(ws, "memo/s2_logo.png")
                await U.go(ws, STAFF, "Sam Staff", f"/memo?id={n['id']}")
                await U.until(ws, "!!document.getElementById('lgs')", 20)
                await F.click(ws, "#lgs [data-lg=seepco]")
                ok(await U.until(ws, "(document.querySelector('#paper .lh img')?.src || '').includes('seepco-logo')", 10), "picking SEEPCO changes the page preview")
                await asyncio.sleep(1); await U.shot(ws, "memo/s3_logo_seepco.png")
    finally:
        proc.terminate()
    print(f"\n{sum(R)}/{len(R)} passed")

asyncio.run(main())
