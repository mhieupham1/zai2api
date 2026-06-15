#!/usr/bin/env python3
"""
End-to-end Z.ai client via Playwright.

Approach (after swap-trick failed):
- Open chat.z.ai logged in with the captured token cookie.
- Type the REAL prompt directly into #chat-input and submit.
- Frontend handles captcha + signature + request.
- We capture the /api/v2/chat/completions response body, parse the SSE stream,
  and print the delta_content tokens.

Run:
    source .venv/bin/activate
    python zai_auto.py "your real prompt"
    python zai_auto.py "your prompt" --headed
"""

import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import argparse
import asyncio
import json
import sys

from playwright.async_api import async_playwright

import zai_client


USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
)


def parse_sse(text: str) -> tuple[list[str], list[str], dict | None]:
    """Return (thinking_chunks, content_chunks, error_obj)."""
    thinking, content, err = [], [], None
    for line in text.splitlines():
        if not line.startswith("data: "):
            continue
        data = line[6:].strip()
        if data == "[DONE]":
            break
        try:
            obj = json.loads(data)
        except json.JSONDecodeError:
            continue
        d = obj.get("data") or {}
        if not isinstance(d, dict):
            continue
        if "error" in d:
            err = d["error"]
            continue
        delta = d.get("delta_content")
        if not delta:
            continue
        phase = d.get("phase") or ""
        if phase == "thinking":
            thinking.append(delta)
        else:
            content.append(delta)
    return thinking, content, err


async def run(real_prompt: str, headed: bool, timeout_ms: int, show_thinking: bool, verbose: bool):
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=not headed)
        ctx = await browser.new_context(user_agent=USER_AGENT)
        await ctx.add_cookies([{
            "name": "token", "value": zai_client.BEARER,
            "domain": "chat.z.ai", "path": "/",
            "httpOnly": False, "secure": True, "sameSite": "Lax",
        }])
        page = await ctx.new_page()

        await page.goto("https://chat.z.ai/", wait_until="domcontentloaded")
        try:
            await page.wait_for_selector("#chat-input", timeout=15000)
        except Exception:
            print("[!] chat-input not found — token expired?", file=sys.stderr)
            await browser.close()
            sys.exit(1)

        # Wait for the chat-completions response that has captcha attached
        # (the first request without captcha returns an error; we want the second).
        def is_real_completion(resp):
            if "/api/v2/chat/completions" not in resp.url:
                return False
            req_body = resp.request.post_data or ""
            return "captcha_verify_param" in req_body

        if verbose:
            print(f"[*] sending prompt: {real_prompt!r}")

        async with page.expect_response(is_real_completion, timeout=timeout_ms) as resp_info:
            await page.click("#chat-input")
            await page.fill("#chat-input", real_prompt)
            await page.press("#chat-input", "Enter")

        resp = await resp_info.value
        if verbose:
            print(f"[*] got response: HTTP {resp.status} {resp.url[:80]}...")

        # Read the full body (SSE stream is closed by the time we get here).
        body = await resp.body()
        text = body.decode("utf-8", errors="replace")

        await browser.close()

        thinking, content, err = parse_sse(text)
        if err:
            print(f"[server-error] {json.dumps(err, ensure_ascii=False)}")
            sys.exit(2)

        if show_thinking and thinking:
            print("=== THINKING ===")
            print("".join(thinking))
            print("\n=== ANSWER ===")
        print("".join(content))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("message", help="Real prompt to send to GLM-5.1")
    ap.add_argument("--headed", action="store_true", help="Show the browser window")
    ap.add_argument("--show-thinking", action="store_true",
                    help="Also print the thinking phase chunks")
    ap.add_argument("--timeout", type=int, default=120000, help="Timeout in ms")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    asyncio.run(run(args.message, args.headed, args.timeout,
                    args.show_thinking, args.verbose))


if __name__ == "__main__":
    main()
