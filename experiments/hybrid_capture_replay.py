#!/usr/bin/env python3
"""
Hướng A — Capture captcha qua Playwright, replay /completions bằng httpx với prompt thật.

Mục tiêu: né bug body-swap (model trả lời về placeholder `_`) bằng cách
không đụng vào request browser tự gọi — abort luôn — rồi tự gửi 1 request
mới với prompt thật + captcha vừa lấy được.

Câu hỏi cần trả lời (3 lần thử):
  1. fresh_ts=False : reuse y hệt timestamp/requestId của browser → captcha chắc chắn ăn
  2. fresh_ts=True  : timestamp/requestId mới → biết được captcha có bind vào ts/reqId không
  3. lặp lại lần 2 sau vài giây → biết captcha có single-use không

Run:
    cd /Users/phamhieu/Project/zai2api
    source .venv/bin/activate
    PYTHONPATH=src python experiments/hybrid_capture_replay.py
    PYTHONPATH=src python experiments/hybrid_capture_replay.py --prompt "viết hàm fibonacci python"
    PYTHONPATH=src python experiments/hybrid_capture_replay.py --headed --fresh-ts
"""

import argparse
import asyncio
import json
import sys
import time
import uuid
from urllib.parse import parse_qs, urlparse

import httpx
from playwright.async_api import async_playwright

import zai_client


USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
)


async def capture_captcha(headless: bool = True, placeholder: str = "_") -> dict:
    """Mở chat.z.ai, gõ placeholder, hứng captcha + metadata rồi abort."""
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=headless)
        context = await browser.new_context(user_agent=USER_AGENT)
        await context.add_cookies([{
            "name": "token", "value": zai_client.BEARER,
            "domain": "chat.z.ai", "path": "/",
            "httpOnly": False, "secure": True, "sameSite": "Lax",
        }])
        page = await context.new_page()

        captured = asyncio.Event()
        result: dict = {}

        async def on_route(route):
            req = route.request
            if "/api/v2/chat/completions" not in req.url:
                await route.continue_()
                return
            try:
                body = json.loads(req.post_data or "{}")
            except Exception:
                await route.continue_()
                return
            captcha = body.get("captcha_verify_param")
            if not captcha:
                # Trang gọi /completions mà chưa có captcha (rare) — bỏ qua, đợi turn sau
                await route.continue_()
                return
            qs = parse_qs(urlparse(req.url).query)
            result["captcha"] = captcha
            result["chat_id"] = body.get("chat_id")
            result["timestamp"] = qs.get("timestamp", [""])[0]
            result["requestId"] = qs.get("requestId", [""])[0]
            result["user_id"] = qs.get("user_id", [""])[0]
            result["query"] = {k: v[0] for k, v in qs.items()}
            result["headers"] = {k.lower(): v for k, v in req.headers.items()}
            result["body"] = body
            captured.set()
            # ABORT — tự gọi lại ở Python
            await route.abort()

        await page.route("**/api/v2/chat/completions*", on_route)

        await page.goto("https://chat.z.ai/", wait_until="domcontentloaded")
        await page.wait_for_selector("#chat-input", timeout=20000)
        await page.click("#chat-input")
        await page.fill("#chat-input", placeholder)
        await page.press("#chat-input", "Enter")

        await asyncio.wait_for(captured.wait(), timeout=30)
        await browser.close()
        return result


def replay(captured: dict, prompt: str, *, fresh_ts: bool, max_lines: int = 200) -> int:
    """Gửi /completions với prompt thật + captcha đã capture."""
    body = json.loads(json.dumps(captured["body"]))  # deep copy
    msgs = body.get("messages") or []
    if msgs and isinstance(msgs[-1], dict):
        msgs[-1]["content"] = prompt
    body["signature_prompt"] = prompt
    # ID cho request mới (không ảnh hưởng signature)
    body["id"] = str(uuid.uuid4())
    body["current_user_message_id"] = str(uuid.uuid4())
    body["current_user_message_parent_id"] = str(uuid.uuid4())

    if fresh_ts:
        ts = int(time.time() * 1000)
        req_id = str(uuid.uuid4())
    else:
        ts = int(captured["timestamp"])
        req_id = captured["requestId"]
    user_id = captured["user_id"]

    sig = zai_client.compute_signature(req_id, ts, user_id, prompt)

    query = dict(captured["query"])
    query["timestamp"] = str(ts)
    query["requestId"] = req_id
    query["signature_timestamp"] = str(ts)

    headers = {
        "accept": "*/*",
        "accept-language": "en-US",
        "authorization": f"Bearer {zai_client.BEARER}",
        "content-type": "application/json",
        "origin": "https://chat.z.ai",
        "referer": f"https://chat.z.ai/c/{captured.get('chat_id', '')}",
        "user-agent": USER_AGENT,
        "x-fe-version": "prod-fe-1.1.46",
        "x-region": "overseas",
        "x-signature": sig,
    }

    print(f"\n[replay] fresh_ts={fresh_ts}  prompt={len(prompt)}c  sig={sig[:16]}…  ts={ts}  req={req_id[:8]}")
    print(f"[replay] captcha_first_32={captured['captcha'][:32]}…")

    answer_chunks: list[str] = []
    thinking_chunks: list[str] = []
    with httpx.stream(
        "POST",
        "https://chat.z.ai/api/v2/chat/completions",
        params=query,
        headers=headers,
        json=body,
        timeout=60,
    ) as resp:
        print(f"[replay] HTTP {resp.status_code}")
        if resp.status_code != 200:
            text = resp.read().decode("utf-8", errors="replace")
            print(text[:1000])
            return resp.status_code

        line_count = 0
        for line in resp.iter_lines():
            if not line or not line.startswith("data: "):
                continue
            line_count += 1
            if line_count > max_lines:
                print("[replay] (cut — too many lines)")
                break
            payload = line[6:].strip()
            if payload == "[DONE]":
                break
            try:
                obj = json.loads(payload)
            except json.JSONDecodeError:
                continue
            d = obj.get("data") or {}
            if not isinstance(d, dict):
                continue
            if "error" in d:
                print(f"[replay][error] {json.dumps(d['error'], ensure_ascii=False)}")
                return resp.status_code
            phase = d.get("phase")
            delta = d.get("delta_content") or ""
            if phase == "thinking" and delta:
                thinking_chunks.append(delta)
            elif phase == "answer" and delta:
                answer_chunks.append(delta)

    thinking = "".join(thinking_chunks)
    answer = "".join(answer_chunks)
    print(f"\n--- thinking ({len(thinking)} chars) ---")
    print(thinking[:400] + ("…" if len(thinking) > 400 else ""))
    print(f"\n--- answer ({len(answer)} chars) ---")
    print(answer[:1000] + ("…" if len(answer) > 1000 else ""))
    print()
    # Verdict đơn giản: prompt thật xuất hiện trong reasoning chứng tỏ model nhận đúng prompt
    if "underscore" in (thinking + answer).lower() and "_" not in prompt:
        print("[verdict] ❌ model vẫn thấy underscore — prompt thật không qua được")
    else:
        print("[verdict] ✅ model trả lời theo prompt thật")
    return resp.status_code


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prompt", default="say hi in exactly 5 words")
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--fresh-ts", action="store_true",
                    help="Sinh timestamp+requestId mới thay vì reuse từ browser")
    ap.add_argument("--repeat", type=int, default=1,
                    help="Replay nhiều lần cùng captcha — kiểm tra single-use")
    args = ap.parse_args()

    print("[*] capturing captcha via Playwright …")
    cap = asyncio.run(capture_captcha(headless=not args.headed))
    print(f"[*] captured  ts={cap['timestamp']}  req={cap['requestId'][:8]}  chat={cap['chat_id']}")

    for i in range(args.repeat):
        print(f"\n========== REPLAY #{i+1}/{args.repeat} ==========")
        replay(cap, args.prompt, fresh_ts=args.fresh_ts)


if __name__ == "__main__":
    main()
