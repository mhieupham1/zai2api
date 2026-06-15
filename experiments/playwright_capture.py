#!/usr/bin/env python3
"""
Playwright-based captcha_verify_param capture for chat.z.ai

Strategy:
1. Launch Chromium with the user's `token` cookie (skip login).
2. Open https://chat.z.ai (or a specific chat).
3. Hook outgoing requests on /api/v2/chat/completions.
4. Auto-send a probe message — the frontend will solve the captcha and
   include `captcha_verify_param` in the body.
5. Intercept that body, print the param, and (optionally) stop the request
   so we don't actually consume a chat turn.

Run:
    source .venv/bin/activate
    python playwright_capture.py
    python playwright_capture.py --headed       # see what happens
    python playwright_capture.py --probe "hi"   # use a different probe message
"""

import argparse
import asyncio
import base64
import json
import sys

from playwright.async_api import async_playwright

# ============== capture from your existing browser session ==============
TOKEN_JWT = "eyJhbGciOiJFUzI1NiIsInR5cCI6IkpXVCJ9.eyJpZCI6ImIzMzZhZTQ0LWY1MmEtNDg2Yy05NzU5LWIzN2E5NjU1NDM5NyIsImVtYWlsIjoibWhpZXVwaGFtMUBnbWFpbC5jb20ifQ.4uUpdMB7Go-olCsSoL6vKmAfp-O6wLg5_ljA7ooHvfilpAVUBsvXBtnY_kmz9E6SiPdqQUBW8Ur-B7CVaIJ9Rw"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
)


def decode_param(b64: str) -> dict | None:
    try:
        return json.loads(base64.b64decode(b64).decode())
    except Exception:
        return None


async def capture(headed: bool, probe: str, timeout_ms: int):
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=not headed)
        context = await browser.new_context(user_agent=USER_AGENT)

        # Inject the auth cookie on BOTH chat.z.ai and .z.ai (parent)
        await context.add_cookies([
            {
                "name": "token",
                "value": TOKEN_JWT,
                "domain": "chat.z.ai",
                "path": "/",
                "httpOnly": False,
                "secure": True,
                "sameSite": "Lax",
            },
            {
                "name": "token",
                "value": TOKEN_JWT,
                "domain": ".z.ai",
                "path": "/",
                "httpOnly": False,
                "secure": True,
                "sameSite": "Lax",
            },
        ])

        page = await context.new_page()

        captured = asyncio.Event()
        result: dict = {}
        all_api_calls: list = []

        def on_request(req):
            url = req.url
            if "/api/" in url or "captcha" in url:
                all_api_calls.append(f"{req.method} {url[:120]}")

            if "/api/v2/chat/completions" not in url:
                return
            body = req.post_data
            if not body:
                return
            try:
                obj = json.loads(body)
            except Exception:
                return
            param = obj.get("captcha_verify_param")
            if not param:
                # Even without captcha, capture the signature/body for inspection
                result["body_no_captcha"] = obj
                result["x_signature"] = req.headers.get("x-signature")
                captured.set()
                return
            decoded = decode_param(param)
            result["captcha_verify_param"] = param
            result["decoded"] = decoded
            result["x_signature"] = req.headers.get("x-signature")
            result["url"] = url
            captured.set()

        async def on_response(resp):
            # Log non-200 responses on chat.z.ai to spot auth failures
            if "chat.z.ai" in resp.url and resp.status >= 400:
                try:
                    text = await resp.text()
                except Exception:
                    text = "<unreadable>"
                print(f"[net !] {resp.status} {resp.url[:100]}  body={text[:200]}")

        page.on("request", on_request)
        page.on("response", on_response)

        print("[*] Navigating to chat.z.ai ...")
        await page.goto("https://chat.z.ai/", wait_until="domcontentloaded")

        # Quick auth check via DOM — login page has different markup
        await asyncio.sleep(2)
        url_now = page.url
        print(f"[*] After navigation, URL = {url_now}")

        # Wait for the chat input to render
        try:
            await page.wait_for_selector("#chat-input", timeout=20000)
            print("[*] #chat-input found")
        except Exception:
            print("[!] #chat-input not found within 20s.")
            try:
                title = await page.title()
                print(f"    page title: {title!r}")
            except Exception:
                pass
            png = "/Users/hieu/WebstormProjects/lab-zai/_pw_failure.png"
            try:
                await page.screenshot(path=png, full_page=True)
                print(f"    screenshot saved: {png}")
            except Exception as e:
                print(f"    screenshot failed: {e}")
            await browser.close()
            return None

        print(f"[*] Typing probe message: {probe!r}")
        await page.click("#chat-input")
        await page.fill("#chat-input", probe)
        await page.press("#chat-input", "Enter")

        print(f"[*] Waiting up to {timeout_ms/1000:.0f}s for /api/v2/chat/completions ...")
        try:
            await asyncio.wait_for(captured.wait(), timeout=timeout_ms / 1000)
        except asyncio.TimeoutError:
            print("[!] Timed out — no /api/v2/chat/completions request seen.")
            print("\n[*] Recent API/captcha calls observed:")
            for c in all_api_calls[-30:]:
                print(f"    {c}")
            png = "/Users/hieu/WebstormProjects/lab-zai/_pw_timeout.png"
            try:
                await page.screenshot(path=png, full_page=True)
                print(f"    screenshot saved: {png}")
            except Exception:
                pass
            await browser.close()
            return None

        await browser.close()
        return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--headed", action="store_true", help="Show the browser window")
    ap.add_argument("--probe", default="hi", help="Message used to trigger the captcha flow")
    ap.add_argument("--timeout", type=int, default=30000, help="Capture timeout in ms")
    args = ap.parse_args()

    out = asyncio.run(capture(args.headed, args.probe, args.timeout))
    if not out:
        sys.exit(1)

    print("\n=== CAPTURED ===")
    print(f"x-signature           = {out.get('x_signature')}")
    print(f"captcha_verify_param  = {out['captcha_verify_param']}")
    if out.get("decoded"):
        print("decoded               =")
        print(json.dumps(out["decoded"], indent=2))


if __name__ == "__main__":
    main()
