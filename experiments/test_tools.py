"""
Test 1: Send a request that would normally need a tool (web_search) and pass mcp_servers=["advanced-search"]
to see if the backend triggers tool_calls in the SSE stream.
"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import asyncio, json, base64
from playwright.async_api import async_playwright
import zai_client

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"

PROBE = "What is the current price of Bitcoin in USD right now? Use web_search if available."

async def main():
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        ctx = await browser.new_context(user_agent=UA)
        await ctx.add_cookies([{
            "name":"token","value":zai_client.BEARER,
            "domain":"chat.z.ai","path":"/","secure":True,"sameSite":"Lax",
        }])
        page = await ctx.new_page()

        captured = {"types": set(), "phases": set(), "events": []}
        done = asyncio.Event()

        async def on_route(route):
            req = route.request
            if "/api/v2/chat/completions" not in req.url:
                await route.continue_(); return
            try:
                body = json.loads(req.post_data or "{}")
            except Exception:
                await route.continue_(); return
            # INJECT mcp_servers
            body["mcp_servers"] = ["advanced-search"]
            body["features"]["web_search"] = True
            body["features"]["auto_web_search"] = True
            new_post = json.dumps(body, ensure_ascii=False)
            await route.continue_(post_data=new_post)

        await page.route("**/api/v2/chat/completions*", on_route)

        async def on_resp(resp):
            if "/api/v2/chat/completions" not in resp.url: return
            try:
                buf = await resp.body()
            except Exception:
                return
            for line in buf.decode("utf-8","replace").splitlines():
                if not line.startswith("data: "): continue
                payload = line[6:].strip()
                if not payload or payload=="[DONE]": continue
                try: obj = json.loads(payload)
                except: continue
                d = obj.get("data", {})
                t = obj.get("type")
                ph = d.get("phase") if isinstance(d,dict) else None
                captured["types"].add(t)
                if ph: captured["phases"].add(ph)
                # capture interesting events (anything non delta_content)
                if isinstance(d, dict):
                    keys = set(d.keys())
                    if keys - {"delta_content","phase"}:
                        captured["events"].append(d)
            done.set()

        page.on("response", on_resp)

        await page.goto("https://chat.z.ai/", wait_until="domcontentloaded")
        await page.wait_for_selector("#chat-input", timeout=20000)
        await page.click("#chat-input")
        await page.fill("#chat-input", PROBE)
        await page.press("#chat-input", "Enter")
        try:
            await asyncio.wait_for(done.wait(), timeout=60)
        except asyncio.TimeoutError:
            print("[!] timeout")
        await asyncio.sleep(3)
        await browser.close()

        print(f"types  = {captured['types']}")
        print(f"phases = {captured['phases']}")
        print(f"non-delta events ({len(captured['events'])}):")
        for ev in captured["events"][:8]:
            print(json.dumps(ev, ensure_ascii=False, indent=2)[:600])
            print("---")

asyncio.run(main())
