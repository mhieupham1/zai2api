"""
Reverse-engineered x-signature for chat.z.ai /api/v2/chat/completions

Source: index-Bk-czBCh.js, function aV(t, e, r)

Formula:
    SECRET    = "key-@@@@)))()((9))-xxx&&&%%%%"        # static, hardcoded in JS
    window    = floor(timestamp_ms / 300_000)            # rotates every 5 min
    inner_key = HMAC_SHA256(SECRET, str(window)).hex()   # 64-char hex string
    msg       = sortedPayload + "|" + base64(prompt) + "|" + timestamp
    x-sig     = HMAC_SHA256(inner_key, msg).hex()

sortedPayload format (from runtime log):
    "requestId,<uuid>,timestamp,<ms>,user_id,<uuid>"
"""

import base64
import hashlib
import hmac

SECRET = "key-@@@@)))()((9))-xxxx&&&%%%%%"


def compute_signature(request_id: str, timestamp_ms: int, user_id: str, prompt: str) -> dict:
    sorted_payload = f"requestId,{request_id},timestamp,{timestamp_ms},user_id,{user_id}"
    window = timestamp_ms // (5 * 60 * 1000)

    inner_key = hmac.new(
        SECRET.encode(),
        str(window).encode(),
        hashlib.sha256,
    ).hexdigest()

    p = base64.b64encode(prompt.encode("utf-8")).decode("ascii")
    msg = f"{sorted_payload}|{p}|{timestamp_ms}"

    sig = hmac.new(inner_key.encode(), msg.encode("utf-8"), hashlib.sha256).hexdigest()

    return {
        "sorted_payload": sorted_payload,
        "window": window,
        "inner_key": inner_key,
        "msg": msg,
        "signature": sig,
    }


def check(label, got, expected):
    ok = got == expected
    mark = "OK" if ok else "FAIL"
    print(f"  [{mark}] {label}")
    print(f"        got      = {got}")
    print(f"        expected = {expected}")
    return ok


def main():
    # ---- Test 1: runtime log ("yes i want new skill") ----
    print("Test 1: prompt='yes i want new skill'")
    out = compute_signature(
        request_id="678333c8-8026-4ca4-8f30-c35a3002ad53",
        timestamp_ms=1781426807511,
        user_id="b336ae44-f52a-486c-9759-b37a96554397",
        prompt="yes i want new skill",
    )
    check(
        "inner_key",
        out["inner_key"],
        "8221fa63351978fd75aed04ec2fcd57633a712411127f6cad72684cdf153a5be",
    )
    print(f"        signature = {out['signature']}")

    # ---- Test 2: original captured curl ("do you know code") ----
    print("\nTest 2: prompt='do you know code' (from curl.txt)")
    out = compute_signature(
        request_id="f42c1811-29c7-49dd-a5a7-cbb396f75707",
        timestamp_ms=1781423148007,
        user_id="b336ae44-f52a-486c-9759-b37a96554397",
        prompt="do you know code",
    )
    check(
        "x-signature",
        out["signature"],
        "4d0cc49d249a4da960e3af59ce1b177f9b355ca2bc0971cd6f00ed8044d51a9c",
    )


if __name__ == "__main__":
    main()
