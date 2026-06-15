#!/usr/bin/env python3
"""
Auto-generate captcha_verify_param for chat.z.ai

Goal: Automatically produce a fresh `captcha_verify_param` that can be used
in the /api/v2/chat/completions request.

Current status (as of analysis):
- We can replicate the HTTP calls for InitCaptchaV3 and VerifyCaptchaV3.
- The hard part is generating a *valid* "data" field inside CaptchaVerifyParam.
  This "data" is produced by the obfuscated dynamic JS (pe.*.js files) after
  running the actual challenge (sliding / behavioral / POW).

Best reliable automation path right now:
1. Use Playwright (real browser engine) to let the official JS do the challenge.
2. Intercept the successful Verify response (or the final packaged param).
3. Package it.

This script provides:
- Pure HTTP helpers (Init / Verify / package) — useful if you can supply "data".
- A Playwright-based extractor (recommended for full auto).

Install:
    pip install playwright requests
    playwright install chromium

Usage examples:
    python gen_captcha_param.py                    # tries Playwright extraction
    python gen_captcha_param.py --mode http        # HTTP only (you must provide data)
"""

import argparse
import base64
import hashlib
import hmac
import json
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

import requests

# ========================== CONSTANTS FROM CAPTURES ==========================
SCENE_ID = "didk33e0"
ACCESS_KEY_ID = "LTAI5tSEBwYMwVKAQGpxmvTd"

# Common DeviceToken seen across multiple captures (seems semi-persistent per "browser profile")
DEVICE_TOKEN = (
    "U0dfV0VCIzM3OTVkMjgyNDJhMTE2MTliYzI1Zjc4NmY4NGU1M2Q0LWgtMTc4MTE1NTU4MDI5MS02OGQ3OGEwOGJmZDI0Zjc3OGI4NjMwOGZlMGUyMTI5Mi"
    "NGblpZL1ZXVjhoa2lZOWtXSUtuMkZLd2ZSOVFraTRGbytscnpaNk03V1BJczB1MUdNOTFqRTl5TDJaZ0J3bzc3ZnpOckZ3Vm1pQmtxTzlGeG9PRFBkdHBq"
    "RlVnV3JSdWNDQ3NLWVd2MTIrT3UvakFnQk1MUHhtNEdnOVRzYXRNNUhhR2lEcVgrdWFJK0M4YjZuWTF0VzhoZklDeEdyZUxsdHMyTGlHeVpiK1hNaDlj"
    "c1BsRHhmaGhQM0RGUHF6enc5cTN3WWhqRTZKTWdCOHZDQlhVd1VKRzkreTdYNHdoVnRzU01xa1RjRDFrc25JRTdEZ0o1M0poWEVYZlBUYXR1Zittd2Q2"
    "eFBnSCtHaDNjYURkSlIvQ05mdmxjVXl3K2Qza295TmozdCt5SG16UUx5SlNyNHpBelJ1MmhPaFFqUGdrM3RhcGYvRmpGTVJvMmRrYktOTU12QzNyLzFj"
    "V29semw3MTlhM3N3RzkxN2FPcmlqV1JxUnF2d2V3T3dHUG5URjFFWGRTUXdzdFpoenRVZGowSDNPaFV5SEo2MUlVZHdkdDErWGpyVm91alF3Q3dSM0Ez"
    "OXlZaEl1dGJMQXlRSWVkM1JJSlRpZUVBZmd0Zk12a1JhaFI2cVVJUmhCK1pxWGM2VGU5K0RrVG15VzZQclJXY25BRlBEbFUvenNnVjZOZXY3aHIzRzRX"
    "VGc3Qmsrd3VMcjAyR3lwaUtJL2x1R2tvSFZ2M3Z1eUJ1WlNYOHZlVmd0ZURFVHM5cUd3MjBDd2luLzBrOVpCdlIvcU80c1UzMWFIYjJ5MVNYTkZvNlhob"
    "WNNMzhxZFp6d3BWa3NnZWplOWtkNGRiejRrYVRGWjBxazdIbFlMYWlCckN5V2U5ZEx5eE16MDR4NzZlQVYxQWdkczg4cVdtMmpOclo1blNnMUwrOG9Xc"
    "EEzc29hSDAyQTJGcys2NXlLVTY2ejBGTCthWWkwZmREYjM1dFg3MWJ1SmN3dHZZZDBJMTZGRkpKU09DTUx6K1EyVEJPYlREZUhUaElIRWpTcTlSc3JGa"
    "GhjdFFscmhBd2ZXdzB6dTc5akUzTTk5L1dJPSM2MTAjZGJhYTIxMzZmZDAxNWZmODU5ODliYTJjNmEyOWFiMGM"
)

CAPTCHA_BASE = "https://no8xfe.captcha-open-southeast.aliyuncs.com/"
CHAT_BASE = "https://chat.z.ai/api/v2/chat/completions"

# You will still need a valid x-signature for the final chat call.
# That is generated client-side by chat.z.ai frontend (separate from Alibaba captcha).

# =============================================================================


def _iso_timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_nonce() -> str:
    return str(uuid.uuid4())


def _sign_alibaba(params: dict, access_key_secret: str = "") -> str:
    """
    Alibaba API V1 style signing (HMAC-SHA1).
    NOTE: The real secret for LTAI5tSEBwYMwVKAQGpxmvTd is not public.
    In browser captures the Signature is pre-computed by the page/JS.

    For full automation without browser, you need either:
      - The AccessKeySecret, or
      - To replicate the exact signing logic the captcha JS uses.

    This function is a placeholder. For now, when using pure HTTP you will
    usually need to copy a fresh Signature + Nonce from a real capture.
    """
    # Sorted canonical string (without Signature)
    sorted_params = sorted(
        (k, v) for k, v in params.items() if k != "Signature"
    )
    canonical = "&".join(f"{k}={v}" for k, v in sorted_params)
    string_to_sign = f"POST&%2F&{quote(canonical, safe='')}"

    key = (access_key_secret + "&").encode()
    signature = base64.b64encode(
        hmac.new(key, string_to_sign.encode(), hashlib.sha1).digest()
    ).decode()
    return signature


def package_captcha_verify_param(certify_id: str, security_token: str, scene_id: str = SCENE_ID) -> str:
    """This is the exact packaging the frontend does (see onBizSuccess in the pe.*.js files)."""
    payload = {
        "certifyId": certify_id,
        "sceneId": scene_id,
        "isSign": True,
        "securityToken": security_token,
    }
    return base64.b64encode(
        json.dumps(payload, separators=(",", ":")).encode()
    ).decode()


def call_init_captcha(device_token: str = DEVICE_TOKEN, language: str = "en", mode: str = "popup"):
    """
    Call InitCaptchaV3.
    In real automation you would compute a fresh Signature.
    Here we return the params you need to sign (or you can paste a fresh signed body).
    """
    ts = _iso_timestamp()
    nonce = _make_nonce()

    params = {
        "AccessKeyId": ACCESS_KEY_ID,
        "SignatureMethod": "HMAC-SHA1",
        "SignatureVersion": "1.0",
        "Format": "JSON",
        "Timestamp": ts,
        "Version": "2023-03-05",
        "Action": "InitCaptchaV3",
        "SceneId": SCENE_ID,
        "Language": language,
        "Mode": mode,
        "UpLang": "true",
        "DeviceToken": device_token,
        "SignatureNonce": nonce,
        # "Signature": "..."  # must be computed or taken from a live capture
    }
    # For now return the dict; user/browser will have the real signed version.
    return params


def call_verify_captcha(certify_id: str, captcha_verify_param: str, device_token: str = DEVICE_TOKEN):
    """
    Call VerifyCaptchaV3.
    You must provide a fresh, valid `captcha_verify_param` (the inner one with "data").
    The outer `captcha_verify_param` you get back from success is what goes into chat.
    """
    ts = _iso_timestamp()
    nonce = _make_nonce()

    body = {
        "AccessKeyId": ACCESS_KEY_ID,
        "SignatureMethod": "HMAC-SHA1",
        "SignatureVersion": "1.0",
        "Format": "JSON",
        "Timestamp": ts,
        "Version": "2023-03-05",
        "Action": "VerifyCaptchaV3",
        "SceneId": SCENE_ID,
        "CertifyId": certify_id,
        "CaptchaVerifyParam": captcha_verify_param,   # this is the complex one with "data"
        "DeviceToken": device_token,
        "SignatureNonce": nonce,
        # "Signature": "..."   # again, needs to be valid
    }
    return body


def package_final_param_from_verify_response(verify_result: dict) -> str:
    """
    After a successful VerifyCaptchaV3, the response contains:
      Result: { securityToken, certifyId, VerifyResult: true, ... }
    Use this to build the final value for the chat.completions body.
    """
    res = verify_result.get("Result", {})
    return package_captcha_verify_param(
        certify_id=res.get("certifyId"),
        security_token=res.get("securityToken"),
    )


# ============================ PLAYWRIGHT PATH (RECOMMENDED) ============================

def extract_with_playwright(headless: bool = True, timeout_ms: int = 45000) -> str | None:
    """
    Use a real browser to let the official Alibaba JS do the hard work.
    It will perform Init → load dynamic JS → run challenge → Verify → onBizSuccess packaging.

    Returns the fresh captcha_verify_param string, or None on failure.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright not installed. Run: pip install playwright && playwright install chromium")
        return None

    param = None

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless, args=["--disable-blink-features=AutomationControlled"])
        context = browser.new_context(
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
            viewport={"width": 1280, "height": 800},
            locale="en-US",
        )
        page = context.new_page()

        # Intercept the chat completions request (or the success callback)
        def handle_request(route, request):
            nonlocal param
            if "/api/v2/chat/completions" in request.url:
                try:
                    post_data = request.post_data_json or {}
                    if "captcha_verify_param" in post_data:
                        param = post_data["captcha_verify_param"]
                        print("[Playwright] Captured captcha_verify_param from chat request!")
                except Exception:
                    pass
            route.continue_()

        page.route("**/*", handle_request)

        # You can also listen for the Verify response directly
        def handle_response(response):
            nonlocal param
            if "no8xfe.captcha-open-southeast.aliyuncs.com" in response.url and "VerifyCaptchaV3" in response.url:
                try:
                    data = response.json()
                    if data.get("Success") and data.get("Result", {}).get("securityToken"):
                        # We can package it here too if we have certifyId
                        res = data["Result"]
                        packaged = package_captcha_verify_param(
                            res.get("certifyId", ""), res["securityToken"]
                        )
                        param = packaged
                        print("[Playwright] Captured securityToken and packaged captcha_verify_param from Verify response!")
                except Exception:
                    pass

        page.on("response", handle_response)

        print("[Playwright] Opening chat.z.ai (you may need to be logged in)...")
        page.goto("https://chat.z.ai", timeout=timeout_ms)

        # TODO: If login is required, you can add code here to handle Google login
        # or use a persistent context with saved cookies.

        # Trigger a message to force captcha (if the site decides it needs one)
        # For demo we just wait a bit and let the user interact, or auto-type.
        try:
            # Simple auto-trigger: type something and send (adjust selector as needed)
            page.wait_for_selector('textarea, [contenteditable="true"], #chat-input', timeout=15000)
            page.fill('textarea, [contenteditable="true"], #chat-input', "hello")
            page.keyboard.press("Enter")
            print("[Playwright] Sent a test message. Waiting for captcha flow...")
        except Exception:
            print("[Playwright] Could not auto-send message. Please interact manually in the browser window if visible.")

        # Wait for capture
        start = time.time()
        while param is None and (time.time() - start) < (timeout_ms / 1000):
            time.sleep(0.5)

        browser.close()

    return param


# ============================ MAIN ============================

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["playwright", "http"], default="playwright",
                        help="playwright = let real browser do the challenge (recommended). http = pure HTTP (you supply data).")
    parser.add_argument("--headless", action="store_true", help="Run Playwright headless")
    parser.add_argument("--data", help="Raw CaptchaVerifyParam 'data' value (for --mode http)")
    parser.add_argument("--certify-id", help="certifyId (for --mode http)")
    args = parser.parse_args()

    if args.mode == "playwright":
        print("=== Using Playwright to auto-generate captcha_verify_param ===")
        result = extract_with_playwright(headless=args.headless)
        if result:
            print("\n=== SUCCESS ===")
            print("captcha_verify_param:")
            print(result)
            print("\nYou can now plug this into zai_chat.py or your chat request.")
        else:
            print("Failed to extract. Make sure you are logged in or run with --headless=false to debug.")

    else:
        # Pure HTTP path (advanced / for when you can generate data yourself)
        if not (args.data and args.certify_id):
            print("For --mode http you must provide --certify-id and --data (the inner data from the challenge).")
            print("Example: python gen_captcha_param.py --mode http --certify-id frLaQd7NMu --data 'JRMlgg02DgRAeA...'")
            return

        inner_param = json.dumps({
            "sceneId": SCENE_ID,
            "certifyId": args.certify_id,
            "deviceToken": DEVICE_TOKEN,
            "data": args.data
        }, separators=(",", ":"))

        print("Calling Verify with your data...")
        # In real use you would sign this properly.
        verify_body = call_verify_captcha(args.certify_id, inner_param)
        print("Prepared Verify body (you still need a valid Signature):")
        print(json.dumps(verify_body, indent=2))

        # If you have a real response, package it:
        # final = package_final_param_from_verify_response(real_response_dict)
        print("\nAfter you get a successful response, use package_final_param_from_verify_response().")


if __name__ == "__main__":
    main()
