#!/usr/bin/env python3
"""
Z.ai chat client with auto-computed x-signature.

Signature is fully reverse-engineered, so this module builds every request
field itself. The only server-side gate that still needs a real browser is the
Aliyun captcha: the server captures `captcha_verify_param` with Playwright and
replays the request with a different prompt through this module.

Session values come from .env (see .env.example). To refresh an expired token,
copy any chat.z.ai request from DevTools into a file and run:

    python fill_env.py captures/curl-<date>.txt

Usage (CLI, needs a captcha param):
    python zai_client.py "your prompt"
    python zai_client.py "your prompt" --captcha "eyJ..."
"""

import argparse
import base64
import hashlib
import hmac
import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
load_dotenv(dotenv_path=ENV_PATH)
load_dotenv()

# ---- crypto ----
SECRET = "key-@@@@)))()((9))-xxxx&&&%%%%%"


def compute_signature(request_id: str, timestamp_ms: int, user_id: str, prompt: str) -> str:
    sorted_payload = f"requestId,{request_id},timestamp,{timestamp_ms},user_id,{user_id}"
    window = timestamp_ms // (5 * 60 * 1000)
    inner_key = hmac.new(SECRET.encode(), str(window).encode(), hashlib.sha256).hexdigest()
    p = base64.b64encode(prompt.encode("utf-8")).decode("ascii")
    msg = f"{sorted_payload}|{p}|{timestamp_ms}"
    return hmac.new(inner_key.encode(), msg.encode("utf-8"), hashlib.sha256).hexdigest()


def decode_jwt(token: str) -> dict:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


# ---- session config (set these in .env; see .env.example) ----
BEARER = os.environ.get("ZAI_BEARER", "").strip()
USER_ID = os.environ.get("ZAI_USER_ID", "").strip() or decode_jwt(BEARER).get("id", "")
DEVICE_ID = os.environ.get("ZAI_DEVICE_ID", "").strip() or "uid_" + uuid.uuid4().hex[:16]
FE_VERSION = os.environ.get("ZAI_FE_VERSION", "prod-fe-1.2.56").strip()
REGION = os.environ.get("ZAI_REGION", "overseas").strip()
COOKIE = os.environ.get("ZAI_COOKIE", "").strip()
DEFAULT_MODEL = (os.environ.get("ZAI_MODEL") or "glm-5.3").strip().lower()
DEFAULT_CAPTCHA = os.environ.get("ZAI_CAPTCHA", "").strip()

BASE_URL = "https://chat.z.ai"
CHAT_URL = f"{BASE_URL}/api/v2/chat/completions"
CHAT_NEW_URL = f"{BASE_URL}/api/v1/chats/new"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)

# Model ids accepted by the z.ai UI (data-value of the model menu items).
SUPPORTED_MODELS = ("glm-5.4", "glm-5.3-flash", "glm-5.3")
MODEL_ALIASES = {
    "glm-5": "glm-5.3",
    "glm-5.1": "glm-5.3",
    "glm-5.2": "glm-5.3",
    "glm-5.3-max": "glm-5.3",
    "x-preview-l": "glm-5.3-flash",
    "glm-5-flash": "glm-5.3-flash",
}

# The composer menu uses different data-values than the public API ids: the
# Flash model is `x-preview-l` (labelled "GLM-5.3-Flash"). A chat must be
# created for the same id the replay body sends, otherwise z.ai answers 403
# "Model not available for current user level".
UI_MODEL_VALUES = {
    "glm-5.4": "glm-5.4",
    "glm-5.3-flash": "x-preview-l",
    "glm-5.3": "glm-5.3",
}
UI_MODEL_LABELS = {
    "glm-5.4": "GLM-5.4",
    "x-preview-l": "GLM-5.3-Flash",
    "glm-5.3": "GLM-5.3",
}


def normalize_model(name: str | None) -> str:
    """Map client model names (including OpenAI aliases) to a z.ai model id."""
    n = (name or "").strip().lower()
    n = MODEL_ALIASES.get(n, n)
    if n in SUPPORTED_MODELS:
        return n
    for m in SUPPORTED_MODELS:  # longest-first ordering above
        if n.startswith(m):
            return m
    return DEFAULT_MODEL


def to_ui_model(name: str | None) -> str:
    """Return the composer-menu data-value for an API model id."""
    return UI_MODEL_VALUES.get(normalize_model(name), UI_MODEL_VALUES["glm-5.3"])


def set_bearer(token: str, persist: bool = True) -> bool:
    """Update the in-memory JWT and (optionally) rewrite ZAI_BEARER in .env.

    The browser rotates the token cookie during a capture; persisting it keeps
    a long-running server working past the ~1h JWT lifetime.
    """
    global BEARER
    token = token.strip()
    if not token or token == BEARER:
        return False
    BEARER = token
    if persist:
        try:
            text = ENV_PATH.read_text()
            new = re.sub(r"(?m)^ZAI_BEARER=.*$", "ZAI_BEARER=" + token, text)
            if new == text:
                new = text.rstrip("\n") + "\nZAI_BEARER=" + token + "\n"
            ENV_PATH.write_text(new)
        except Exception:
            pass
    return True


def mint_guest_session() -> tuple[str, str]:
    """Get an anonymous guest token (the account JWT expires after ~1h and
    z.ai has no refresh endpoint). Returns (token, user_id)."""
    resp = requests.get(
        f"{BASE_URL}/api/v1/auths/",
        headers={"accept": "application/json", "user-agent": UA},
        timeout=20,
    )
    resp.raise_for_status()
    data = resp.json()
    token = data.get("token") or ""
    claims = decode_jwt(token)
    return token, claims.get("id") or data.get("id", "")


def set_guest(token: str, user_id: str) -> None:
    """Switch the in-memory session to a guest token (not persisted to .env)."""
    global BEARER, USER_ID
    BEARER = token
    USER_ID = user_id


def api_headers(*, accept: str = "application/json", extra: dict | None = None) -> dict:
    headers = {
        "accept": accept,
        "accept-language": "en-US",
        "authorization": f"Bearer {BEARER}",
        "content-type": "application/json",
        "origin": BASE_URL,
        "user-agent": UA,
        "x-region": REGION,
        "x-fe-version": FE_VERSION,
        "x-device-id": DEVICE_ID,
    }
    if COOKIE:
        headers["cookie"] = COOKIE
    if extra:
        headers.update(extra)
    return headers


def create_chat(model: str | None = None) -> str:
    """Create a new chat (POST /api/v1/chats/new) and return its id."""
    model = to_ui_model(model)
    message_id = str(uuid.uuid4())
    now = int(time.time())
    body = {
        "chat": {
            "id": "",
            "title": "New Chat",
            "models": [model],
            "history": {
                "messages": {
                    message_id: {
                        "id": message_id,
                        "parentId": None,
                        "childrenIds": [],
                        "role": "user",
                        "content": "hi",
                        "timestamp": now,
                        "models": [model],
                    }
                },
                "currentId": message_id,
            },
            "tags": [],
            "flags": ["general_agent"],
            "features": [
                {"server": "web_search_h", "status": "hidden", "type": "web_search"},
                {"server": "tool_selector_h", "status": "hidden", "type": "tool_selector"},
                {"server": "hidden-thinking", "status": "hidden", "type": "hidden-thinking"},
            ],
            "mcp_servers": [],
            "enable_thinking": True,
            "reasoning_effort": "max",
            "auto_web_search": False,
            "message_version": 1,
            "extra": {},
            "timestamp": now * 1000,
            "type": "general_agent",
        }
    }
    resp = requests.post(CHAT_NEW_URL, headers=api_headers(), json=body, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    return data.get("id") or (data.get("chat") or {}).get("id") or ""


def build_query(timestamp_ms: int, request_id: str, chat_id: str) -> dict:
    return {
        "timestamp": str(timestamp_ms),
        "requestId": request_id,
        "user_id": USER_ID,
        "version": "0.0.1",
        "platform": "web",
        "token": BEARER,
        "user_agent": UA,
        "language": "en-US",
        "languages": "en-US,ja,en,vi",
        "timezone": "Asia/Saigon",
        "cookie_enabled": "true",
        "screen_width": "1920",
        "screen_height": "1080",
        "screen_resolution": "1920x1080",
        "viewport_height": "929",
        "viewport_width": "1152",
        "viewport_size": "1152x929",
        "color_depth": "24",
        "pixel_ratio": "1",
        "current_url": f"{BASE_URL}/c/{chat_id}",
        "pathname": f"/c/{chat_id}",
        "search": "",
        "hash": "",
        "host": "chat.z.ai",
        "hostname": "chat.z.ai",
        "protocol": "https:",
        "referrer": "",
        "title": "New Chat | Z.ai - Advanced AI Chatbot & Agent powered by GLM-5.3-Flash",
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


def build_body(message: str, chat_id: str, captcha: str | None, model: str | None = None) -> dict:
    now = datetime.now()
    body = {
        "stream": True,
        "model": to_ui_model(model),
        "messages": [{"role": "user", "content": message}],
        "signature_prompt": message,
        "params": {},
        "extra": {},
        "features": {
            "image_generation": False,
            "web_search": False,
            "preview_mode": True,
            "flags": ["general_agent"],
            "auto_web_search": False,
            "vlm_tools_enable": False,
            "vlm_web_search_enable": False,
            "vlm_website_mode": False,
            "enable_thinking": True,
            "reasoning_effort": "max",
        },
        "variables": {
            "{{USER_NAME}}": os.environ.get("ZAI_USER_NAME", "User"),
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


def chat(message: str, captcha: str | None, chat_id: str | None = None,
         model: str | None = None, verbose: bool = False) -> bool:
    chat_id = chat_id or create_chat(model)
    ts = int(time.time() * 1000)
    req_id = str(uuid.uuid4())
    sig = compute_signature(req_id, ts, USER_ID, message)

    headers = api_headers(
        accept="*/*",
        extra={
            "referer": f"{BASE_URL}/c/{chat_id}",
            "x-signature": sig,
        },
    )
    query = build_query(ts, req_id, chat_id)
    body = build_body(message, chat_id, captcha, model)

    if verbose:
        print(f"chat_id   = {chat_id}")
        print(f"timestamp = {ts}")
        print(f"requestId = {req_id}")
        print(f"signature = {sig}")
        print(f"captcha   = {'<sent>' if captcha else '<omitted>'}")
        print()

    resp = requests.post(CHAT_URL, params=query, headers=headers, json=body, stream=True, timeout=180)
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

        d = obj.get("data", {})
        if isinstance(d, dict) and "error" in d:
            print(f"\n[server-error] {json.dumps(d['error'], ensure_ascii=False)}")
            return False

        if isinstance(d, dict) and "delta_content" in d:
            print(d["delta_content"], end="", flush=True)
            continue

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
    p.add_argument("--chat-id", default=None)
    p.add_argument("--model", default=DEFAULT_MODEL)
    p.add_argument("-v", "--verbose", action="store_true")
    a = p.parse_args()

    captcha = None if a.no_captcha else a.captcha
    chat(a.message, captcha, a.chat_id, a.model, a.verbose)


if __name__ == "__main__":
    main()
