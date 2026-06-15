#!/usr/bin/env python3
"""
Goal: Call https://chat.z.ai/api/v2/chat/completions successfully.

This script focuses on making the actual chat request work.
It uses the latest captured values from "how old are you" as defaults.

Critical pieces that expire very fast:
- captcha_verify_param (contains securityToken)
- x-signature (per-request signature)
- The short Bearer token (app JWT)

Usage:
    python call_zai_completions.py "How old are you really?"

    # With fresh values from your browser capture
    python call_zai_completions.py "your message" \
        --captcha "eyJ...new..." \
        --signature "f80060...new..." \
        --chat-id "129ae4eb-..."

You still need to obtain fresh captcha_verify_param + x-signature from a real browser session
(after the site does the Alibaba CAPTCHA dance).
"""

import argparse
import json
import sys
import time
import uuid
from datetime import datetime, timezone

import requests

# ==================== LATEST CAPTURED VALUES (from "how old are you") ====================
# These were valid at the moment of capture. They will likely be expired now.
# Replace them with fresh ones using --captcha and --signature flags.

DEFAULT_BEARER = "eyJhbGciOiJFUzI1NiIsInR5cCI6IkpXVCJ9.eyJpZCI6ImIzMzZhZTQ0LWY1MmEtNDg2Yy05NzU5LWIzN2E5NjU1NDM5NyIsImVtYWlsIjoibWhpZXVwaGFtMUBnbWFpbC5jb20ifQ.4uUpdMB7Go-olCsSoL6vKmAfp-O6wLg5_ljA7ooHvfilpAVUBsvXBtnY_kmz9E6SiPdqQUBW8Ur-B7CVaIJ9Rw"

# From curl-how-old-are-you.txt
DEFAULT_X_SIGNATURE = "f80060923d8cc89c2d4891df44513229c6d11462e173c43bf1e3f27c6bbd8765"

DEFAULT_CAPTCHA_VERIFY_PARAM = "eyJjZXJ0aWZ5SWQiOiJOQk54clQ4NXRsIiwic2NlbmVJZCI6ImRpZGszM2UwIiwiaXNTaWduIjp0cnVlLCJzZWN1cml0eVRva2VuIjoiNm9PbzdlNzJuQTYxdVZMaVpWS2lMWXFGMW05ck9ubzN2RUlQSkthTDdLTHhDSnFiMVVCd1JwbDRwN0VjRlRnZGdLZXhvQ2E3VmVnMnJRMzhBb1RTcjlqUGNxYWZscWJRTFpRZFgycllkLzhiaG5xaElwQzdTblJsSXhHUHNxdlgifQ=="

DEFAULT_USER_ID = "b336ae44-f52a-486c-9759-b37a96554397"
DEFAULT_CHAT_ID = "129ae4eb-adad-4224-a65a-388f4197ebcf"

# ==================== HELPERS ====================

def build_query_params(user_id: str, chat_id: str | None = None) -> dict:
    """Builds the very long query string that the frontend sends.
    Many of these are fingerprinting fields. Some may be optional, but it's safer to keep most of them.
    """
    ts = int(time.time() * 1000)
    req_id = str(uuid.uuid4())

    current_url = f"https://chat.z.ai/c/{chat_id}" if chat_id else "https://chat.z.ai/c/"
    pathname = f"/c/{chat_id}" if chat_id else "/c/"

    return {
        "timestamp": str(ts),
        "requestId": req_id,
        "user_id": user_id,
        "version": "0.0.1",
        "platform": "web",
        "token": DEFAULT_BEARER,   # the short JWT also goes in query
        "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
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
        "current_url": current_url,
        "pathname": pathname,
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
        "signature_timestamp": str(ts),
    }


def build_chat_body(
    message: str,
    user_id: str,
    chat_id: str,
    captcha_verify_param: str,
) -> dict:
    """Constructs the request body in the exact shape the frontend uses."""
    now = datetime.now()
    msg_id = str(uuid.uuid4())
    parent_id = str(uuid.uuid4())
    req_id = str(uuid.uuid4())

    return {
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
        "id": req_id,
        "current_user_message_id": msg_id,
        "current_user_message_parent_id": parent_id,
        "background_tasks": {
            "title_generation": True,
            "tags_generation": True,
        },
        "captcha_verify_param": captcha_verify_param,
    }


def call_completions(
    message: str,
    captcha_verify_param: str,
    x_signature: str,
    user_id: str = DEFAULT_USER_ID,
    chat_id: str = DEFAULT_CHAT_ID,
    bearer: str = DEFAULT_BEARER,
    verbose: bool = False,
):
    url = "https://chat.z.ai/api/v2/chat/completions"
    headers = {
        "accept": "*/*",
        "accept-language": "en-US",
        "authorization": f"Bearer {bearer}",
        "content-type": "application/json",
        "origin": "https://chat.z.ai",
        "sec-ch-ua": '"Chromium";v="148", "Google Chrome";v="148", "Not/A)Brand";v="99"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"macOS"',
        "sec-fetch-dest": "empty",
        "sec-fetch-mode": "cors",
        "sec-fetch-site": "same-origin",
        "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
        "x-fe-version": "prod-fe-1.1.46",
        "x-region": "overseas",
        "x-signature": x_signature,
    }

    query = build_query_params(user_id, chat_id)
    body = build_chat_body(message, user_id, chat_id, captcha_verify_param)

    if verbose:
        print("=== REQUEST ===")
        print("POST", url)
        print("Headers (important):")
        for k in ["authorization", "x-signature", "x-fe-version", "x-region"]:
            print(f"  {k}: {headers.get(k, '')[:80]}...")
        print("\nBody (pretty):")
        print(json.dumps(body, indent=2, ensure_ascii=False))
        print()

    try:
        resp = requests.post(
            url,
            params=query,
            headers=headers,
            json=body,
            stream=True,
            timeout=90,
        )
    except Exception as e:
        print(f"Request failed: {e}")
        return False

    print(f"HTTP Status: {resp.status_code}")

    if resp.status_code != 200:
        print("Response text (first 2000 chars):")
        print(resp.text[:2000])
        return False

    print("=== STREAMING RESPONSE ===\n")

    full_text = []
    for line in resp.iter_lines(decode_unicode=True):
        if not line:
            continue
        if verbose:
            print("RAW:", repr(line)[:200])

        if line.startswith("data: "):
            data = line[6:].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
                # Handle error objects (CAPTCHA still required, etc.)
                if "error" in obj.get("data", {}):
                    err = obj["data"]["error"]
                    print(f"\n[SERVER ERROR] {err.get('code')}: {err.get('detail')}")
                    if "verify_code" in err:
                        print(f"  verify_code: {err['verify_code']}")
                    continue

                # Normal delta content
                if "choices" in obj:
                    delta = obj["choices"][0].get("delta", {})
                    content = delta.get("content") or delta.get("text") or ""
                    if content:
                        print(content, end="", flush=True)
                        full_text.append(content)
            except json.JSONDecodeError:
                if data and data != "[DONE]":
                    print(data, end="", flush=True)
                    full_text.append(data)

    print("\n\n=== END OF STREAM ===")
    return True


def main():
    parser = argparse.ArgumentParser(description="Call Z.ai chat completions endpoint")
    parser.add_argument("message", nargs="?", default="how old are you", help="Message to send")
    parser.add_argument("--captcha", dest="captcha_param", default=DEFAULT_CAPTCHA_VERIFY_PARAM,
                        help="Full captcha_verify_param value")
    parser.add_argument("--signature", dest="x_signature", default=DEFAULT_X_SIGNATURE,
                        help="x-signature header value (64 hex chars)")
    parser.add_argument("--chat-id", default=DEFAULT_CHAT_ID, help="Existing chat_id to continue")
    parser.add_argument("--user-id", default=DEFAULT_USER_ID)
    parser.add_argument("--bearer", default=DEFAULT_BEARER)
    parser.add_argument("-v", "--verbose", action="store_true", help="Show full request and raw SSE")
    args = parser.parse_args()

    success = call_completions(
        message=args.message,
        captcha_verify_param=args.captcha_param,
        x_signature=args.x_signature,
        user_id=args.user_id,
        chat_id=args.chat_id,
        bearer=args.bearer,
        verbose=args.verbose,
    )

    if not success:
        print("\nTips to make it succeed:")
        print("1. Get a VERY fresh captcha_verify_param (right after the site accepts the CAPTCHA).")
        print("2. Get the matching x-signature from the same request in DevTools.")
        print("3. Use --verbose to see exactly what the server complains about.")
        print("4. For real automation, consider Playwright to let the real frontend do the captcha + signature.")


if __name__ == "__main__":
    main()
