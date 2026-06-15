#!/usr/bin/env python3
"""
Level 1 captcha replay test.

Goal: see how strict Aliyun's check is on InitCaptchaV3 with an old DeviceToken.

Strategy:
1. Replay InitCaptchaV3 request VERBATIM (old Timestamp, old SignatureNonce, old Signature).
   If accepted -> Aliyun doesn't enforce timestamp drift strictly. Unlikely but worth testing.
2. Replay InitCaptchaV3 with FRESH Timestamp+Nonce but reusing old DeviceToken,
   try common Aliyun AccessKeySecret patterns.
3. Print response to see what fields come back (especially `securityToken`).
"""

import time
import uuid
import urllib.parse
import hmac
import hashlib
import base64
import json
import requests


# ---- Captured values from curl.txt ----
ENDPOINT = "https://no8xfe.captcha-open-southeast.aliyuncs.com/"
ACCESS_KEY_ID = "LTAI5tSEBwYMwVKAQGpxmvTd"

# Old DeviceToken from a real browser session (captured 2026-06-14)
DEVICE_TOKEN = (
    "U0dfV0VCIzM3OTVkMjgyNDJhMTE2MTliYzI1Zjc4NmY4NGU1M2Q0LWgtMTc4MTE1NTU4MDI5MS02OGQ3OGEwOGJmZDI0Zjc3OGI4NjMwOGZlMGUyMTI5MiNGblpZL1ZXVjhoa2lZOWtXSUtuMkZLd2ZSOVFraTRGbytscnpaNk03V1BJczB1MUdNOTFqRTl5TDJaZ0J3bzc3ZnpOckZ3Vm1pQmtxTzlGeG9PRFBkdHBqRlVnV3JSdWNDQ3NLWVd2MTIrT3UvakFnQk1MUHhtNEdnOVRzYXRNNUhhR2lEcVgrdWFJK0M4YjZuWTF0VzhoZklDeEdyZUxsdHMyTGlHeVpiK1hNaDljc1BsRHhmaGhQM0RGUHF6enc5cTN3WWhqRTZKTWdCOHZDQlhVd1VKRzkreTdYNHdoVnRzU01xa1RjRDFrc25JRTdEZ0o1M0poWEVYZlBUYXR1Zittd2Q2eFBnSCtHaDNjYURkSlIvQ05mdmxjVXl3K2Qza295TmozdCt5SG16UUx5SlNyNHpBelJ1MmhPaFFqUGdrM3RhcGYvRmpGTVJvMmRrYktOTU12QzNyLzFjV29semw3MTlhM3N3RzkxN2FPcmlqV1JxUnF2d2V3T3dHUG5URjFFWGRTUXdzdFpoenRVZGowSDNPaFV5SEo2MUlVZHdkdDErWGpyVm91alF3Q3dSM0EzOXlZaEl1dGJMQXlRSWVkM1JJSlRpZUVBZmd0Zk12a1JhaFI2cVVJUmhCK1pxWGM2VGU5K0RrVG15VzZQclJXY25BRlBEbFUvenNnVjZOZXY3aHIzRzRXVGc3Qmsrd3VMcjAyR3lwaUtJL2x1R2tvSFZ2M3Z1eUJ1WlNYOHZlVmd0ZURFVHM5cUd3MjBDd2luLzBrOVpCdlIvcU80c1UzMWFIYjJ5MVNYTkZvNlhobWNNMzhxZFp6d3BWa3NnZWplOWtkNGRiejRrYVRGWjBxazdIbFlMYWlCckN5V2U5ZEx5eE16MDR4NzZlQVYxQWdkczg4cVdtMmpOclo1blNnMUwrOG9XcEEzc29hSDAyQTJGcys2NXlLVTY2ejBGTCthWWkwZmREYjM1dFg3MWJ1SmN3dHZZZDBJMTZGRkpKU09DTUx6K1EyVEJPYlREZUhUaElIRWpTcTlSc3JGaGhjdFFscmhBd2ZXdzB6dTc5akUzTTk5L1dJPSM2MTAjZGJhYTIxMzZmZDAxNWZmODU5ODliYTJjNmEyOWFiMGM="
)
SCENE_ID = "didk33e0"
PREFIX = "no8xfe"  # the host prefix


# ---- Original verbatim request body (from curl.txt line 84) ----
ORIGINAL_BODY = (
    "AccessKeyId=LTAI5tSEBwYMwVKAQGpxmvTd"
    "&SignatureMethod=HMAC-SHA1"
    "&SignatureVersion=1.0"
    "&Format=JSON"
    "&Timestamp=2026-06-14T07%3A45%3A48Z"
    "&Version=2023-03-05"
    "&Action=InitCaptchaV3"
    "&SceneId=didk33e0"
    "&Language=en"
    "&Mode=popup"
    "&UpLang=true"
    f"&DeviceToken={urllib.parse.quote(DEVICE_TOKEN)}"
    "&SignatureNonce=772fbee3-7897-4be2-97fc-12effe8de6f6"
    "&Signature=7K9JeS7z2XEGZRGP19MwjQ7b6E4%3D"
)

COMMON_HEADERS = {
    "accept": "*/*",
    "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
    "origin": "https://chat.z.ai",
    "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
}


def test_1_verbatim_replay():
    """Test 1: replay the exact original request, see if Aliyun accepts old timestamp."""
    print("=" * 70)
    print("TEST 1: Verbatim replay (old timestamp 2026-06-14T07:45:48Z)")
    print("=" * 70)

    r = requests.post(ENDPOINT, headers=COMMON_HEADERS, data=ORIGINAL_BODY, timeout=20)
    print(f"HTTP {r.status_code}")
    try:
        body = r.json()
        print(json.dumps(body, indent=2, ensure_ascii=False))
    except Exception:
        print(r.text[:1500])
    return r


def aliyun_signature(method: str, params: dict, secret: str) -> str:
    """Compute Aliyun POP signature (HMAC-SHA1 of canonicalized params)."""
    sorted_items = sorted(params.items())
    canonical = "&".join(
        f"{urllib.parse.quote(k, safe='')}={urllib.parse.quote(v, safe='')}"
        for k, v in sorted_items
    )
    string_to_sign = (
        f"{method}&{urllib.parse.quote('/', safe='')}&"
        f"{urllib.parse.quote(canonical, safe='')}"
    )
    sig = hmac.new(
        (secret + "&").encode(),
        string_to_sign.encode(),
        hashlib.sha1,
    ).digest()
    return base64.b64encode(sig).decode()


def test_2_fresh_timestamp(secret: str):
    """Test 2: fresh Timestamp+Nonce, sign with given AccessKeySecret."""
    print("=" * 70)
    print(f"TEST 2: Fresh timestamp, sign with AccessKeySecret = {secret!r}")
    print("=" * 70)

    params = {
        "AccessKeyId": ACCESS_KEY_ID,
        "Action": "InitCaptchaV3",
        "DeviceToken": DEVICE_TOKEN,
        "Format": "JSON",
        "Language": "en",
        "Mode": "popup",
        "SceneId": SCENE_ID,
        "SignatureMethod": "HMAC-SHA1",
        "SignatureNonce": str(uuid.uuid4()),
        "SignatureVersion": "1.0",
        "Timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "UpLang": "true",
        "Version": "2023-03-05",
    }
    sig = aliyun_signature("POST", params, secret)
    params["Signature"] = sig

    body = "&".join(
        f"{urllib.parse.quote(k, safe='')}={urllib.parse.quote(v, safe='')}"
        for k, v in params.items()
    )
    r = requests.post(ENDPOINT, headers=COMMON_HEADERS, data=body, timeout=20)
    print(f"HTTP {r.status_code}")
    try:
        out = r.json()
        print(json.dumps(out, indent=2, ensure_ascii=False))
    except Exception:
        print(r.text[:1500])
    return r


def main():
    # Step 1: verbatim replay
    test_1_verbatim_replay()
    print()

    # Step 2: try with fresh timestamp + a few candidate "secret" values
    # Aliyun frontend SDK typically uses an empty secret or a public scoped one.
    candidates = [
        "",                    # empty secret
        ACCESS_KEY_ID,         # echo of AccessKeyId (some SDKs do this)
        "captcha",             # common scoped name
    ]
    for s in candidates:
        test_2_fresh_timestamp(s)
        print()


if __name__ == "__main__":
    main()
