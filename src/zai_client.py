#!/usr/bin/env python3
"""
Minimal Z.ai chat client with auto-computed x-signature.

Now that signature is fully reverse-engineered, this script generates everything
itself except the captcha_verify_param (which still needs a real browser captcha).

Usage:
    python zai_client.py "your prompt"
    python zai_client.py "your prompt" --no-captcha   # try without captcha
    python zai_client.py "your prompt" --captcha "eyJ..."  # paste fresh captcha
"""

import argparse
import base64
import hashlib
import hmac
import json
import sys
import time
import uuid
from datetime import datetime, timezone

import requests

# ---- crypto ----
SECRET = "key-@@@@)))()((9))-xxxx&&&%%%%%"


def compute_signature(request_id: str, timestamp_ms: int, user_id: str, prompt: str) -> str:
    sorted_payload = f"requestId,{request_id},timestamp,{timestamp_ms},user_id,{user_id}"
    window = timestamp_ms // (5 * 60 * 1000)
    inner_key = hmac.new(SECRET.encode(), str(window).encode(), hashlib.sha256).hexdigest()
    p = base64.b64encode(prompt.encode("utf-8")).decode("ascii")
    msg = f"{sorted_payload}|{p}|{timestamp_ms}"
    return hmac.new(inner_key.encode(), msg.encode("utf-8"), hashlib.sha256).hexdigest()


# ---- session config (replace BEARER when expired) ----
BEARER = "eyJhbGciOiJFUzI1NiIsInR5cCI6IkpXVCJ9.eyJpZCI6ImIzMzZhZTQ0LWY1MmEtNDg2Yy05NzU5LWIzN2E5NjU1NDM5NyIsImVtYWlsIjoibWhpZXVwaGFtMUBnbWFpbC5jb20ifQ.0a_Z6t3BQY8aLaThVLBYmj4br0I0ZdMJ7JZ3y0JkDBmWVuoJPNAptsKKan0I693gGvU0awDvmRh8GCWPhAG0tg"
USER_ID = "b336ae44-f52a-486c-9759-b37a96554397"
DEFAULT_CAPTCHA = "eyJjZXJ0aWZ5SWQiOiJmckxhUWQ3Tk11Iiwic2NlbmVJZCI6ImRpZGszM2UwIiwiaXNTaWduIjp0cnVlLCJzZWN1cml0eVRva2VuIjoiNm9PbzdlNzJuQTYxdVZMaVpWS2lMWXFGMW05ck9ubzN2RUlQSkthTDdLTHhDSnFiMVVCd1JwbDRwN0VjRlRnZHI4Nm85cGZkbjkzMkxvMGMwZlBQRTlqUGNxYWZscWJRTFpRZFgycllkLzhiaG5xaElwQzdTblJsSXhHUHNxdlgifQ=="

URL = "https://chat.z.ai/api/v2/chat/completions"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"


def build_query(timestamp_ms: int, request_id: str, chat_id: str) -> dict:
    return {
        "timestamp": str(timestamp_ms),
        "requestId": request_id,
        "user_id": USER_ID,
        "version": "0.0.1",
        "platform": "web",
        "token": BEARER,
        "user_agent": UA,
        "language": "vi-VN",
        "languages": "vi-VN,vi,fr-FR,fr,en-US,en",
        "timezone": "Asia/Saigon",
        "cookie_enabled": "true",
        "screen_width": "1920",
        "screen_height": "1080",
        "screen_resolution": "1920x1080",
        "viewport_height": "883",
        "viewport_width": "1072",
        "viewport_size": "1072x883",
        "color_depth": "24",
        "pixel_ratio": "1",
        "current_url": f"https://chat.z.ai/c/{chat_id}",
        "pathname": f"/c/{chat_id}",
        "search": "",
        "hash": "",
        "host": "chat.z.ai",
        "hostname": "chat.z.ai",
        "protocol": "https:",
        "referrer": "",
        "title": "Z.ai - Free AI Chatbot & Agent powered by GLM-5.1 & GLM-5",
        "timezone_offset": "-420",
        "local_time": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "utc_time": datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT"),
        "is_mobile": "false",
        "is_touch": "false",
        "max_touch_points": "0",
        "browser_name": "Chrome",
        "os_name": "Mac OS",
        "signature_timestamp": str(timestamp_ms),
    }


def build_body(message: str, chat_id: str, captcha: str | None) -> dict:
    now = datetime.now()
    body = {
        "stream": True,
        "model": "GLM-5.1",
        "messages": [{"role": "user", "content": message}],
        "signature_prompt": message,
        "params": {},
        "extra": {},
        "features": {
            "image_generation": False,
            "web_search": False,
            "auto_web_search": False,
            "preview_mode": True,
            "flags": [],
            "vlm_tools_enable": False,
            "vlm_web_search_enable": False,
            "vlm_website_mode": False,
            "enable_thinking": True,
        },
        "variables": {
            "{{USER_NAME}}": "Hiếu Phạm Minh",
            "{{USER_LOCATION}}": "Unknown",
            "{{CURRENT_DATETIME}}": now.strftime("%Y-%m-%d %H:%M:%S"),
            "{{CURRENT_DATE}}": now.strftime("%Y-%m-%d"),
            "{{CURRENT_TIME}}": now.strftime("%H:%M:%S"),
            "{{CURRENT_WEEKDAY}}": now.strftime("%A"),
            "{{CURRENT_TIMEZONE}}": "Asia/Saigon",
            "{{USER_LANGUAGE}}": "en-US",
        },
        "chat_id": chat_id,
        "id": str(uuid.uuid4()),
        "current_user_message_id": str(uuid.uuid4()),
        "current_user_message_parent_id": str(uuid.uuid4()),
        "background_tasks": {"title_generation": True, "tags_generation": True},
    }
    if captcha:
        body["captcha_verify_param"] = captcha
    return body


def chat(message: str, captcha: str | None, chat_id: str, verbose: bool = False) -> bool:
    ts = int(time.time() * 1000)
    req_id = str(uuid.uuid4())
    sig = compute_signature(req_id, ts, USER_ID, message)

    headers = {
        "accept": "*/*",
        "accept-language": "en-US",
        "authorization": f"Bearer {BEARER}",
        "content-type": "application/json",
        "origin": "https://chat.z.ai",
        "referer": f"https://chat.z.ai/c/{chat_id}",
        "user-agent": UA,
        "x-fe-version": "prod-fe-1.1.46",
        "x-region": "overseas",
        "x-signature": sig,
    }

    query = build_query(ts, req_id, chat_id)
    body = build_body(message, chat_id, captcha)

    if verbose:
        print(f"timestamp = {ts}")
        print(f"requestId = {req_id}")
        print(f"signature = {sig}")
        print(f"captcha   = {'<sent>' if captcha else '<omitted>'}")
        print()

    resp = requests.post(URL, params=query, headers=headers, json=body, stream=True, timeout=60)
    print(f"HTTP {resp.status_code}")
    if resp.status_code != 200:
        print(resp.text[:2000])
        return False

    print("--- response ---")
    for line in resp.iter_lines(decode_unicode=True):
        if not line or not line.startswith("data: "):
            continue
        data = line[6:].strip()
        if data == "[DONE]":
            break
        try:
            obj = json.loads(data)
        except json.JSONDecodeError:
            continue

        # error inside stream
        d = obj.get("data", {})
        if isinstance(d, dict) and "error" in d:
            print(f"\n[server-error] {json.dumps(d['error'], ensure_ascii=False)}")
            return False

        # GLM streaming format: {data: {delta_content: "..."}}
        if isinstance(d, dict) and "delta_content" in d:
            print(d["delta_content"], end="", flush=True)
            continue

        # OpenAI-compatible
        if "choices" in obj:
            delta = obj["choices"][0].get("delta", {})
            content = delta.get("content") or delta.get("text") or ""
            if content:
                print(content, end="", flush=True)

    print("\n--- end ---")
    return True


def main():
    p = argparse.ArgumentParser()
    p.add_argument("message", nargs="?", default="hello, briefly say hi")
    p.add_argument("--captcha", default=DEFAULT_CAPTCHA)
    p.add_argument("--no-captcha", action="store_true", help="Test if server requires captcha")
    p.add_argument("--chat-id", default=str(uuid.uuid4()))
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()

    captcha = None if a.no_captcha else a.captcha
    chat(a.message, captcha, a.chat_id, a.verbose)


if __name__ == "__main__":
    main()
