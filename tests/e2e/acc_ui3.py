"""Request -> approve (temporary) -> visible -> change -> expire, through the real pages on the 8094 test server."""
import asyncio, base64, itertools, os, subprocess, sys, time
S = os.environ.get("VIRA_E2E_DIR") or os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))); sys.path.insert(0, REPO); os.chdir(REPO)
import web_auth, aiohttp
import access_module as A
EDGE = os.environ.get("VIRA_E2E_BROWSER") or r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
B = "http://127.0.0.1:8094"
def cookie(oid, name): return web_auth.sign({"oid": oid, "tid": web_auth.TENANT_ID, "name": name, "email": "x@example.com", "exp": int(time.time()) + 3600})
ADMIN, STAFF = "11111111-2222-3333-4444-777700000001", "11111111-2222-3333-4444-777700000002"
ids = itertools.count(1)
async def cdp(ws, m, **p):
    i = next(ids); await ws.send_json({"id": i, "method": m, "params": p})
    while True:
        msg = await ws.receive_json()
        if msg.get("id") == i: return msg.get("result", {})
async def js(ws, e):
    r = await cdp(ws, "Runtime.evaluate", expression=e, returnByValue=True, awaitPromise=True)
    if "exceptionDetails" in r: return "JS ERROR: " + str(r["exceptionDetails"].get("exception", {}).get("description", r["exceptionDetails"]))[:300]
    return r.get("result", {}).get("value")
async def shot(ws, n):
    path = os.path.join(S, ".out", n); os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "wb").write(base64.b64decode((await cdp(ws, "Page.captureScreenshot", format="png"))["data"]))
async def until(ws, cond, secs=20):
    for _ in range(secs * 2):
        if await js(ws, cond) is True: return True
        await asyncio.sleep(.5)
    return False
async def go(ws, who, name, url):
    await cdp(ws, "Network.setCookie", name=web_auth.SESSION_COOKIE, value=cookie(who, name), domain="127.0.0.1", path="/")
    await cdp(ws, "Page.navigate", url=B + url)
VISIBLE = "(k => { const el = document.querySelector('#modules [data-key=' + k + ']'); return !!el && getComputedStyle(el).display !== 'none'; })"

async def main():
    # start clean: no access for the staff test user
    A._db("DELETE FROM dbo.AccessGrants WHERE PrincipalKey = ?", (STAFF,))
    A._db("DELETE FROM dbo.AccessRequests WHERE UserObjectId = ?", (STAFF,))
    proc = subprocess.Popen([EDGE, "--headless=new", "--remote-debugging-port=9381", "--user-data-dir=" + os.path.join(S, ".out", "edge_acc"), "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        async with aiohttp.ClientSession() as s:
            for _ in range(40):
                try: t = await (await s.get("http://127.0.0.1:9381/json")).json(); break
                except Exception: await asyncio.sleep(0.5)
            async with s.ws_connect(next(x for x in t if x["type"] == "page")["webSocketDebuggerUrl"], max_msg_size=0) as ws:
                await cdp(ws, "Emulation.setDeviceMetricsOverride", width=1366, height=860, deviceScaleFactor=1, mobile=False)
                await cdp(ws, "Page.enable")
                # 1. staff: locked modules are nowhere on screen
                await go(ws, STAFF, "Sam Staff", "/app?new=1")
                await until(ws, "typeof me !== 'undefined' && !!me.access")
                print("1 locked:", await js(ws, "me.access.locked.join(',')"))
                print("  ld in menu visible:", await js(ws, VISIBLE + "('ld')"), "| tickets visible:", await js(ws, VISIBLE + "('tickets')"))
                print("  any locked visible anywhere:", await js(ws, "[...document.querySelectorAll('[data-key]')].filter(el => getComputedStyle(el).display !== 'none' && me.access.locked.includes(MODULES.flatMap(g=>g.items).find(i=>i.key===el.dataset.key)?.perm)).map(e=>e.dataset.key).join(',') || 'none'"))
                print("  empty groups hidden:", await js(ws, "[...document.querySelectorAll('#modules .group')].filter(g=>getComputedStyle(g).display!=='none').map(g=>g.querySelector('.gh').textContent.trim()).join(' | ')"))
                print("  My access shown:", await js(ws, "getComputedStyle(document.getElementById('myAccessBtn')).display !== 'none'"), "| admin hidden:", await js(ws, "document.getElementById('adminBtn').hidden"))
                await shot(ws, "acc3_staff_menu.png")
                # 2. staff asks for LD for 1 week
                await js(ws, "document.getElementById('myAccessBtn').click()")
                print("2 my access modal:", await until(ws, "!document.getElementById('modal').hidden && document.getElementById('modalFrame').src.includes('/access')", 5))
                await go(ws, STAFF, "Sam Staff", "/access?request=ld")
                print("  request dialog:", await until(ws, "!!document.getElementById('rf')"))
                await js(ws, "document.getElementById('reason').value = 'LD reports for the Q1 purchase orders'; document.querySelector('#dur [data-d=\"7\"]').click()")
                await shot(ws, "acc3_request.png")
                await js(ws, "document.getElementById('rf').requestSubmit()")
                print("  sent, pending:", await until(ws, "!!D && D.requests.some(r => r.module === 'ld' && r.status === 'pending')"))
                await asyncio.sleep(.6); await shot(ws, "acc3_myrequests.png")
                # 3. admin sees the badge, approves
                await go(ws, ADMIN, "Ada Admin", "/app?new=1")
                await until(ws, "typeof me !== 'undefined' && !!me.access")
                print("3 admin badge:", await js(ws, "document.getElementById('adminReqs').hidden ? 'hidden' : document.getElementById('adminReqs').textContent"))
                await go(ws, ADMIN, "Ada Admin", "/admin/access")
                print("  opened on Requests:", await until(ws, "typeof tab !== 'undefined' && tab === 'requests' && !!document.querySelector('[data-approve]')"))
                await shot(ws, "acc3_admin_requests.png")
                rid = await js(ws, "S.requests.find(r => r.module === 'ld' && r.status === 'pending' && r.name === 'Sam Staff').id")
                await js(ws, f"document.querySelector('[data-approve=\"{rid}\"]').click()")
                print("  approve dialog preset to date:", await js(ws, "document.getElementById('ddur').dataset.v + ' ' + document.getElementById('ddurDate').value"))
                await shot(ws, "acc3_approve.png")
                await js(ws, "document.getElementById('dnote').value = 'Approved for Q1'; document.getElementById('df').requestSubmit()")
                print("  approved:", await until(ws, f"S.requests.find(r => r.id === {rid}).status === 'approved'"))
                await js(ws, "tab = 'access'; draw()"); await asyncio.sleep(.5)
                print("  listed as temporary:", await js(ws, "entries().filter(e => e.what === 'module' && e.name === 'Sam Staff').map(e => e.label + ' ' + e.expires).join(',')"))
                await shot(ws, "acc3_admin_access.png")
                # 4. staff: LD now on screen, temporary on My access
                await go(ws, STAFF, "Sam Staff", "/app?new=1")
                await until(ws, "typeof me !== 'undefined' && !!me.access")
                print("4 staff ld visible:", await js(ws, VISIBLE + "('ld')"))
                await go(ws, STAFF, "Sam Staff", "/access")
                await until(ws, "!!D")
                print("  my access badge:", await js(ws, "[...document.querySelectorAll('.mod')].find(m => m.querySelector('h3').textContent === 'LD calculator')?.querySelector('.badge').textContent"))
                await shot(ws, "acc3_myaccess.png")
                # 5. admin makes it permanent, then it expires
                await go(ws, ADMIN, "Ada Admin", "/admin/access#access")
                await until(ws, "!!document.getElementById('list') && !!S")
                gid = await js(ws, "S.grants.find(g => g.name === 'Sam Staff' && g.module === 'ld').id")
                await js(ws, f"document.querySelector('[data-edit=\"module:{gid}\"]').click()")
                await js(ws, "document.querySelector('#edur [data-d=permanent]').click(); document.getElementById('ef').requestSubmit()")
                print("5 made permanent:", await until(ws, f"S.grants.find(g => g.id === {gid})?.expires === null"))
                A._db("UPDATE dbo.AccessGrants SET ExpiresAt = DATEADD(minute, -1, GETDATE()) WHERE GrantId = ?", (gid,))
                A._last_sweep = 0; A._forget()
                async def fake(oid): return {"email": "staff.test@example.com", "name": "Sam Staff", "department": "Procurement QA", "job": None, "groups": set(), "group_names": {}}
                A.profile = fake
                print("  after expiry staff has ld:", "ld" in await A.permissions(STAFF))
                A._sweep()
                print("  expiry logged:", A._db("SELECT TOP 1 Action, Detail FROM dbo.AccessAudit WHERE Action = 'access.expired' ORDER BY AuditId DESC", fetch=True))
                await js(ws, "load()"); await asyncio.sleep(.8)
                await js(ws, "document.querySelector('#af [data-f=expired]').click()"); await asyncio.sleep(.3)
                print("  shown under Ended:", await js(ws, "document.querySelectorAll('#list tr.expired').length"))
                await js(ws, "tab = 'history'; draw()"); await asyncio.sleep(1.2)
                await shot(ws, "acc3_history.png")
                print("  history actions:", await js(ws, "[...document.querySelectorAll('#main tbody .badge')].slice(0, 6).map(b => b.textContent).join(', ')"))
                # 6. phone width
                await cdp(ws, "Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=2, mobile=True)
                await js(ws, "tab = 'requests'; draw()"); await asyncio.sleep(.5); await shot(ws, "acc3_phone_admin.png")
                print("6 phone overflow:", await js(ws, "document.documentElement.scrollWidth > innerWidth"))
                await go(ws, STAFF, "Sam Staff", "/access"); await until(ws, "!!D"); await asyncio.sleep(.5); await shot(ws, "acc3_phone_mine.png")
                print("  phone overflow mine:", await js(ws, "document.documentElement.scrollWidth > innerWidth"))
    finally:
        proc.kill()
asyncio.run(main())
