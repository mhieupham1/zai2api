#!/usr/bin/env python3
"""Probe: dump raw z.ai SSE chunks to see how thinking vs answer is signaled."""

import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import asyncio
import json
import sys

from playwright.async_api import async_playwright

import zai_client

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
)

HOOK = r"""
(() => {
  if (window.__zaiHook) return;
  window.__zaiHook = true;
  const orig = window.fetch;
  window.fetch = async function (input, init) {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    const r = await orig.apply(this, arguments);
    if (url.includes('/api/v2/chat/completions') && r.body) {
      const [a, b] = r.body.tee();
      (async () => {
        const reader = a.getReader();
        const dec = new TextDecoder();
        try {
          while (true) {
            const { done, value } = await reader.read();
            if (done) { window.__push('__DONE__'); break; }
            window.__push(dec.decode(value, { stream: true }));
          }
        } catch (e) { window.__push('__DONE__'); }
      })();
      return new Response(b, { status: r.status, statusText: r.statusText, headers: r.headers });
    }
    return r;
  };
})();
"""


async def main():
    prompt = sys.argv[1] if len(sys.argv) > 1 else "say hi briefly in one sentence"
    seen_phases = set()
    samples_per_phase: dict[str, list] = {}

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        ctx = await browser.new_context(user_agent=USER_AGENT)
        await ctx.add_cookies([{
            "name": "token", "value": zai_client.BEARER,
            "domain": "chat.z.ai", "path": "/",
            "httpOnly": False, "secure": True, "sameSite": "Lax",
        }])
        page = await ctx.new_page()

        done_flag = asyncio.Event()
        leftover = {"buf": ""}
        all_events = []

        def on_chunk(text: str):
            if text == "__DONE__":
                done_flag.set()
                return
            leftover["buf"] += text
            while "\n\n" in leftover["buf"]:
                ev, leftover["buf"] = leftover["buf"].split("\n\n", 1)
                for line in ev.split("\n"):
                    if not line.startswith("data: "):
                        continue
                    payload = line[6:].strip()
                    if not payload or payload == "[DONE]":
                        continue
                    try:
                        obj = json.loads(payload)
                    except json.JSONDecodeError:
                        continue
                    all_events.append(obj)
                    d = obj.get("data", {})
                    if isinstance(d, dict):
                        # Try to find a phase-like field
                        for k in ("phase", "type", "stage", "content_type", "edit_type"):
                            v = d.get(k)
                            if v is not None:
                                key = f"{k}={v}"
                                seen_phases.add(key)
                                samples_per_phase.setdefault(key, []).append(d)

        await page.expose_function("__push", on_chunk)
        await page.add_init_script(HOOK)
        await page.goto("https://chat.z.ai/", wait_until="domcontentloaded")
        await page.wait_for_selector("#chat-input", timeout=20000)
        await page.click("#chat-input")
        await page.fill("#chat-input", prompt)
        await page.press("#chat-input", "Enter")

        try:
            await asyncio.wait_for(done_flag.wait(), timeout=120)
        except asyncio.TimeoutError:
            print("[!] timeout")

        await browser.close()

    print(f"\n=== TOTAL EVENTS: {len(all_events)} ===")
    print(f"=== DISCRIMINATING FIELDS SEEN: {sorted(seen_phases)} ===\n")

    # Show first event's full keys
    if all_events:
        print("--- FIRST EVENT (keys at top + data keys) ---")
        first = all_events[0]
        print("top-level keys:", list(first.keys()))
        d = first.get("data", {})
        if isinstance(d, dict):
            print("data keys:", list(d.keys()))
        print("first event raw:")
        print(json.dumps(first, indent=2, ensure_ascii=False)[:2000])
        print()

    # Show 1 sample per phase
    for key, samples in samples_per_phase.items():
        print(f"--- SAMPLE for {key} (out of {len(samples)} events) ---")
        # Trim long content for readability
        s = dict(samples[0])
        for k, v in list(s.items()):
            if isinstance(v, str) and len(v) > 200:
                s[k] = v[:200] + f"... <+{len(v)-200} chars>"
        print(json.dumps(s, indent=2, ensure_ascii=False))
        print()

    # Last event for finish info
    if all_events:
        print("--- LAST EVENT ---")
        last = all_events[-1]
        s_last = json.dumps(last, indent=2, ensure_ascii=False)
        print(s_last[:2000])


asyncio.run(main())
