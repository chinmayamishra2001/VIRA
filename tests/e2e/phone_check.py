"""Every VIRA page at phone width (390 x 844): nothing may be wider than the screen (no sideways scrolling).
Runs against the 8097 test server (sign_server.py: LOCAL database, made-up people). Screenshots go to .out/phone_*.png.
Prints "N/M passed" like the other checks; with --only name,name checks just those pages."""
import asyncio, json, os, subprocess, sys, time
exec(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "acc_ui3.py"), encoding="utf-8").read().split(chr(10) + "async def main")[0])
B = "http://127.0.0.1:8097"
ADMIN3 = "11111111-2222-3333-4444-777700000003"          # the test server makes this one an administrator

PAGES = ["/start", "/app", "/external", "/approvals", "/documents", "/connectors", "/compress", "/access", "/access-requests",
         "/feedback", "/memo", "/sign", "/flipbook/upload", "/dashboards", "/automations", "/plugins", "/pr-check", "/guide",
         "/idp-reviews", "/sharepoint", "/forbidden", "/admin/access", "/admin/access-requests", "/admin/ai-models",
         "/admin/external", "/admin/feedback", "/admin/memo-companies"]
WIDE = """(() => { const W = document.documentElement.clientWidth, out = [];
  const clipped = e => { for (let p = e.parentElement; p && p !== document.body; p = p.parentElement) {
      const s = getComputedStyle(p); if (/(auto|scroll|hidden|clip)/.test(s.overflowX)) { const r = p.getBoundingClientRect(); return r.right <= W + 2; } } return false; };
  document.querySelectorAll('body *').forEach(e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);
    if (e.closest('svg') && e.tagName.toLowerCase() !== 'svg') return;      // icon parts: the icon itself is checked
    if (!r.width || r.right <= W + 2 || s.position === 'fixed' || s.visibility === 'hidden' || e.closest('[hidden],dialog:not([open])')) return;
    if (clipped(e)) return;                                   // inside a box that scrolls or clips on its own: fine
    out.push((e.id ? '#' + e.id : e.tagName.toLowerCase() + (typeof e.className === 'string' && e.className.trim() ? '.' + e.className.trim().split(/\\s+/).slice(0, 2).join('.') : '')) + ' ' + Math.round(r.right)); });
  return JSON.stringify({ page: document.documentElement.scrollWidth, screen: W, wide: [...new Set(out)].slice(0, 8) }); })()"""


async def main():
    only = next((a.split("=", 1)[1].split(",") for a in sys.argv[1:] if a.startswith("--only=")), None)
    pages = [p for p in PAGES if not only or p.strip("/").replace("/", "-") in only]
    proc = subprocess.Popen([EDGE, "--headless=new", "--remote-debugging-port=9384", "--user-data-dir=" + os.path.join(S, ".out", "edge_phone"),
                             "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    passed = 0
    try:
        async with aiohttp.ClientSession() as s:
            for _ in range(40):
                try:
                    t = await (await s.get("http://127.0.0.1:9384/json")).json(); break
                except Exception:
                    await asyncio.sleep(0.5)
            async with s.ws_connect(next(x for x in t if x["type"] == "page")["webSocketDebuggerUrl"], max_msg_size=0) as ws:
                await cdp(ws, "Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=2, mobile=True)
                await cdp(ws, "Page.enable")
                for url in pages:
                    name = url.strip("/").replace("/", "-")
                    await go(ws, ADMIN3, "Ada Admin", url)
                    await asyncio.sleep(3.5)
                    r = json.loads(await js(ws, WIDE) or "{}")
                    ok = r and r["page"] <= r["screen"] + 2 and not r["wide"]
                    passed += bool(ok)
                    where = await js(ws, "location.pathname")
                    print(f"{'ok  ' if ok else 'WIDE'} {url:24} -> {where:22} page {r.get('page')}px / {r.get('screen')}px {'' if ok else r.get('wide')}")
                    await shot(ws, f"phone_{name or 'home'}.png")
    finally:
        proc.kill()
    print(f"{passed}/{len(pages)} passed")


asyncio.run(main())
