#!/usr/bin/env python3
"""
Clean reproduction of chat.z.ai /api/v2/chat/completions

Usage examples:
    python zai_chat.py "Hello, tell me a short joke"
    python zai_chat.py --message "Explain Python decorators" --no-thinking

You MUST replace the tokens below with fresh values captured from your browser
after logging in and (if required) completing the CAPTCHA.
"""

import argparse
import json
import sys
import time
import uuid
from datetime import datetime

import requests

# ============================ CONFIG - REPLACE THESE ============================
# These values were taken from a browser capture on 2026-06-14.
# They are almost certainly expired / one-time-use now.

BEARER_TOKEN = "eyJhbGciOiJFUzI1NiIsInR5cCI6IkpXVCJ9.eyJpZCI6ImIzMzZhZTQ0LWY1MmEtNDg2Yy05NzU5LWIzN2E5NjU1NDM5NyIsImVtYWlsIjoibWhpZXVwaGFtMUBnbWFpbC5jb20ifQ.4uUpdMB7Go-olCsSoL6vKmAfp-O6wLg5_ljA7ooHvfilpAVUBsvXBtnY_kmz9E6SiPdqQUBW8Ur-B7CVaIJ9Rw"

# Latest values from curl-new-you-are-smart.txt (message: "you are smart")
X_SIGNATURE = "2837a1dc38b6738c3392571651176a8059f2901ddfd017950a87bb70952b4866"

# Fresh captcha_verify_param captured right before sending "you are smart".
# Note: These expire quickly. Capture a new one from DevTools after each CAPTCHA solve.
CAPTCHA_VERIFY_PARAM = "eyJjZXJ0aWZ5SWQiOiJmckxhUWQ3Tk11Iiwic2NlbmVJZCI6ImRpZGszM2UwIiwiaXNTaWduIjp0cnVlLCJzZWN1cml0eVRva2VuIjoiNm9PbzdlNzJuQTYxdVZMaVpWS2lMWXFGMW05ck9ubzN2RUlQSkthTDdLTHhDSnFiMVVCd1JwbDRwN0VjRlRnZHI4Nm85cGZkbjkzMkxvMGMwZlBQRTlqUGNxYWZscWJRTFpRZFgycllkLzhiaG5xaElwQzdTblJsSXhHUHNxdlgifQ=="

USER_ID = "b336ae44-f52a-486c-9759-b37a96554397"

# Optional: a chat_id you want to continue. Leave empty to let server create new.
CHAT_ID = "129ae4eb-adad-4224-a65a-388f4197ebcf"   # from the capture

# ==============================================================================

BASE_URL = "https://chat.z.ai/api/v2/chat/completions"

DEFAULT_HEADERS = {
    "accept": "*/*",
    "accept-language": "en-US",
    "authorization": f"Bearer {BEARER_TOKEN}",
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
    "x-signature": X_SIGNATURE,
}


def build_payload(message: str, enable_thinking: bool = True, chat_id: str | None = None) -> dict:
    """Build the request body in the shape the frontend uses."""
    now = datetime.now()
    msg_id = str(uuid.uuid4())
    parent_id = str(uuid.uuid4())  # in real flow this comes from previous message

    payload = {
        "stream": True,
        "model": "GLM-5.1",
        "messages": [
            {"role": "user", "content": message}
        ],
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
            "enable_thinking": enable_thinking,
        },
        "variables": {
            "{{USER_NAME}}": "Hiếu Phạm Minh",   # change if you want
            "{{USER_LOCATION}}": "Unknown",
            "{{CURRENT_DATETIME}}": now.strftime("%Y-%m-%d %H:%M:%S"),
            "{{CURRENT_DATE}}": now.strftime("%Y-%m-%d"),
            "{{CURRENT_TIME}}": now.strftime("%H:%M:%S"),
            "{{CURRENT_WEEKDAY}}": now.strftime("%A"),
            "{{CURRENT_TIMEZONE}}": "Asia/Saigon",
            "{{USER_LANGUAGE}}": "en-US",
        },
        "chat_id": chat_id or CHAT_ID or str(uuid.uuid4()),
        "id": str(uuid.uuid4()),
        "current_user_message_id": msg_id,
        "current_user_message_parent_id": parent_id,
        "background_tasks": {
            "title_generation": True,
            "tags_generation": True,
        },
        "captcha_verify_param": CAPTCHA_VERIFY_PARAM,
    }
    return payload


def build_query_params() -> dict:
    """
    These are the heavy fingerprint / tracking params.
    Many may be optional. The server probably cares most about:
      - token (in query)
      - user_id
      - timestamp / signature_timestamp
    """
    ts = int(time.time() * 1000)
    req_id = str(uuid.uuid4())

    return {
        "timestamp": str(ts),
        "requestId": req_id,
        "user_id": USER_ID,
        "version": "0.0.1",
        "platform": "web",
        "token": BEARER_TOKEN,   # same as the short JWT in Authorization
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
        "current_url": "https://chat.z.ai/c/" + (CHAT_ID or ""),
        "pathname": "/c/" + (CHAT_ID or ""),
        "search": "",
        "hash": "",
        "host": "chat.z.ai",
        "hostname": "chat.z.ai",
        "protocol": "https:",
        "referrer": "",
        "title": "Z.ai - Free AI Chatbot & Agent powered by GLM-5.1 & GLM-5",
        "timezone_offset": "-420",
        "local_time": datetime.utcnow().isoformat() + "Z",
        "utc_time": datetime.utcnow().strftime("%a, %d %b %Y %H:%M:%S GMT"),
        "is_mobile": "false",
        "is_touch": "false",
        "max_touch_points": "0",
        "browser_name": "Chrome",
        "os_name": "Mac OS",
        "signature_timestamp": str(ts),
    }


def stream_chat(message: str, enable_thinking: bool = True, verbose: bool = False):
    """Send the request and stream the response."""
    payload = build_payload(message, enable_thinking=enable_thinking)
    params = build_query_params()
    headers = DEFAULT_HEADERS.copy()

    if verbose:
        print("=== REQUEST ===")
        print("POST", BASE_URL)
        print("Query params (keys):", list(params.keys()))
        print("Body (pretty):")
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        print()

    try:
        resp = requests.post(
            BASE_URL,
            params=params,
            headers=headers,
            json=payload,
            stream=True,
            timeout=60,
        )
    except Exception as e:
        print(f"Request failed: {e}", file=sys.stderr)
        return

    if resp.status_code != 200:
        print(f"HTTP {resp.status_code}", file=sys.stderr)
        print(resp.text[:2000], file=sys.stderr)
        return

    print("=== STREAMING RESPONSE ===\n")

    full_text = []
    error_info = None

    for line in resp.iter_lines(decode_unicode=True):
        if not line:
            continue
        if verbose:
            print("RAW:", repr(line))

        if line.startswith("data: "):
            data = line[6:].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)

                # Handle error responses from Z.ai (CAPTCHA, rate limit, etc.)
                if "error" in obj.get("data", {}):
                    err = obj["data"]["error"]
                    error_info = err
                    print(f"\n[ERROR] {err.get('code')}: {err.get('detail')}")
                    if "verify_code" in err:
                        print(f"        verify_code: {err['verify_code']}")
                    if "captcha_error_type" in err:
                        print(f"        captcha_error_type: {err['captcha_error_type']}")
                    continue

                # Common OpenAI-compatible / GLM shapes
                if "choices" in obj:
                    delta = obj["choices"][0].get("delta", {})
                    content = delta.get("content") or delta.get("text") or ""
                    if content:
                        print(content, end="", flush=True)
                        full_text.append(content)
                elif "content" in obj:
                    print(obj["content"], end="", flush=True)
                    full_text.append(obj["content"])
                elif "text" in obj:
                    print(obj["text"], end="", flush=True)
                    full_text.append(obj["text"])
                elif "data" in obj and isinstance(obj["data"], dict) and "content" in obj["data"]:
                    c = obj["data"]["content"]
                    print(c, end="", flush=True)
                    full_text.append(c)
            except json.JSONDecodeError:
                if data and data != "[DONE]":
                    print(data, end="", flush=True)
                    full_text.append(data)

    print("\n\n=== END ===")
    if error_info:
        print(f"\n[Final error object] {json.dumps(error_info, ensure_ascii=False)}")
    elif not full_text:
        print("(No content extracted — the SSE format may be different or an error occurred. Try --verbose)")


def main():
    parser = argparse.ArgumentParser(description="Clean Z.ai chat client (GLM-5.1)")
    parser.add_argument("message", nargs="?", default="you are smart",
                        help="The message to send (default: 'you are smart')")
    parser.add_argument("--no-thinking", action="store_true",
                        help="Disable enable_thinking feature")
    parser.add_argument("--new-chat", action="store_true",
                        help="Force a new chat_id instead of reusing the captured one")
    parser.add_argument("--captcha", dest="captcha_param",
                        help="Override captcha_verify_param (paste fresh value from DevTools)")
    parser.add_argument("--signature", dest="x_signature",
                        help="Override x-signature (64 hex chars)")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="Print request details and raw SSE lines")
    args = parser.parse_args()

    global CAPTCHA_VERIFY_PARAM, X_SIGNATURE
    if args.captcha_param:
        CAPTCHA_VERIFY_PARAM = args.captcha_param
    if args.x_signature:
        X_SIGNATURE = args.x_signature

    chat_id = None if args.new_chat else CHAT_ID

    stream_chat(
        message=args.message,
        enable_thinking=not args.no_thinking,
        verbose=args.verbose,
    )


if __name__ == "__main__":
    main()
