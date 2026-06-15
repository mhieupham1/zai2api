#!/usr/bin/env python3
"""
Test 2: Can we replay VerifyCaptchaV3 verbatim?

Strategy:
  Step A: Replay InitCaptchaV3 verbatim (we already know this works → fresh certifyId).
  Step B: Replay VerifyCaptchaV3 verbatim (with the OLD certifyId from curl.txt).
          → If server returns success + a securityToken, we can build a fresh
            captcha_verify_param without ever solving the real CAPTCHA.

  Step C: If B works, assemble captcha_verify_param and try chat.z.ai again.

The VerifyCaptchaV3 body we replay was captured at 2026-06-14T07:45:48Z and
contains the ORIGINAL certifyId (6URT4AZe2q) plus a `data` field which is the
encrypted behavior signature.

If replay succeeds → Aliyun does NOT bind certifyId to a single use,
                     and `data` is not nonce-bound.  Massive win.
If replay fails    → we learn whether the failure is "certifyId expired" or
                     "data nonce mismatch".
"""

import urllib.parse

import requests

# ---- captured body of the original VerifyCaptchaV3 request (curl.txt line 110-123) ----
ORIGINAL_VERIFY_BODY = (
    "AccessKeyId=LTAI5tSEBwYMwVKAQGpxmvTd"
    "&SignatureMethod=HMAC-SHA1"
    "&SignatureVersion=1.0"
    "&Format=JSON"
    "&Timestamp=2026-06-14T07%3A45%3A48Z"
    "&Version=2023-03-05"
    "&Action=VerifyCaptchaV3"
    "&SceneId=didk33e0"
    "&CertifyId=6URT4AZe2q"
    "&CaptchaVerifyParam=%7B%22sceneId%22%3A%22didk33e0%22%2C%22certifyId%22%3A%226URT4AZe2q%22%2C%22deviceToken%22%3A%22U0dfV0VCIzM3OTVkMjgyNDJhMTE2MTliYzI1Zjc4NmY4NGU1M2Q0LWgtMTc4MTE1NTU4MDI5MS02OGQ3OGEwOGJmZDI0Zjc3OGI4NjMwOGZlMGUyMTI5MiNGblpZL1ZXVjhoa2lZOWtXSUtuMkZLd2ZSOVFraTRGbytscnpaNk03V1BJczB1MUdNOTFqRTl5TDJaZ0J3bzc3ZnpOckZ3Vm1pQmtxTzlGeG9PRFBkdHBqRlVnV3JSdWNDQ3NLWVd2MTIrT3UvakFnQk1MUHhtNEdnOVRzYXRNNUhhR2lEcVgrdWFJK0M4YjZuWTF0VzhoZklDeEdyZUxsdHMyTGlHeVpiK1hNaDljc1BsRHhmaGhQM0RGUHF6enc5cTN3WWhqRTZKTWdCOHZDQlhVd1VKRzkreTdYNHdoVnRzU01xa1RjRDFrc25JRTdEZ0o1M0poWEVYZlBUYXR1Zittd2Q2eFBnSCtHaDNjYURkSlIvR0RMakYva1dUN1VFRURWT0xHb0FKQmdnc2VnTmI1UTM2OEduNVVhc3NwZ0N6T2dqbE5zVlhUOGsvaGlQR3Y1bml3WGNSQ0RDdm01ck5rS2ZJU3IwZXJGbmN6MVVMWjJWQUdpY3R4VmF2OVVpa21TTVVyNEpudDNCUWpwK3kybzllUi9YYW5aNHRJUGFkRG5lWGFxenJGSGdQMWhQcjI3eTFqT1dsVE9EaGdnMzNtaWh1SjN5dlBvcGkrNkRnV1lWY0daT1VCSVpLK1g2T0RZbS82SG4vclU1L09jZ0ttM2NYR0tVSUR2TzRzb0p4LzNWSWJzQzBaTUlRSVlkek1ld2k1R3FNUERWMzg1eG9ZYWErYUsrdk1kU0lGZnZyQmFEdnlXM1I5QjEvZ2tibGp5YVVwSmMyY1pwcmxHcHV5LzdyM2FjYitWaDMzOEN1b01zS0JlMDVpNTBCVzY1Z0l4TEJqUGR6emV0UndOVStjNXhtQzdqT2p6L2FvRmFxaHErdXhxQ1dOSmFCbGUrdDcvWStlbHZIdEk2YjR3ejV0eVpzNU1jTTBIeWRiRFk3ZUc4enlyTmxFcjArT2czV1BiYlJWeEFmcHI5NytIdkY1WUhlMTFLYmRqYWRDTWlGbm5hdHZnbmEyb0VkSllvZUdoaTNMTlRPNEFpRFlUWEREZDdyVFQvSDNOaUtha0tDc2hjVjl2RVU5S2kvQ1BPOWtXNVF4aElreE5LWXNiWnRma05VeWFXakRocUd3M0NnaURhcEl1REtlYjZ4d3dkUGxNQ0wwL1Bycz0jNjEwIzA1NmZjY2I0MjQyZmFkZGRmZjJjMWRmMGQ0NjJiMTJl%22%2C%22data%22%3A%22JRMlgg03WARAeAIXewRHEBrxeZgmfxdXs24ybkGmB%2BFQjW6A%2FE99ezkSEW5uNOxVxLcLEzeG7h2PmQ%2Ffn%2FVw2o5UBHs7TwdkECYGZgw5amk%2FOi0WDS5NaeB6bmoOeBjpRiRIEh8ENi07SXMtf2tL6DZ6bJZYsBYT4k6TWJzVn6FVe35tDAItTGZneRtrj1w8JpkaJA1HLjhGDH1hGHFULDtASR58kzUM0loZBTIPFxF2qDI3AgH9TjiPmihrR2I9PR4wZV9uEmc%3D%22%7D"
    "&SignatureNonce=5d8e8bfa-2997-486e-b744-c2e05d6f0a22"
    "&Signature=QjGeB4KJymwbrG5S4x6GK3dR1UU%3D"
)

VERIFY_URL = "https://no8xfe.captcha-open-southeast.aliyuncs.com/"

HEADERS = {
    "accept": "*/*",
    "accept-language": "vi-VN,vi;q=0.9,en-US;q=0.6,en;q=0.5",
    "content-type": "application/x-www-form-urlencoded; charset=UTF-8",
    "origin": "https://chat.z.ai",
    "user-agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
    "sec-fetch-site": "cross-site",
}


def banner(s):
    print("\n" + "=" * 70)
    print(s)
    print("=" * 70)


def post_form(label: str, body: str):
    print(f"--- {label} ---")
    r = requests.post(VERIFY_URL, headers=HEADERS, data=body, timeout=20)
    print(f"HTTP {r.status_code}")
    print(r.text)
    print()
    return r


def main():
    banner("TEST A: Replay VerifyCaptchaV3 EXACTLY as captured")
    # No modifications at all — same timestamp, same signature, same body.
    post_form("verbatim replay", ORIGINAL_VERIFY_BODY)

    banner("TEST B: Same body, just bump SignatureNonce → still expect 401")
    body_b = ORIGINAL_VERIFY_BODY.replace(
        "SignatureNonce=5d8e8bfa-2997-486e-b744-c2e05d6f0a22",
        "SignatureNonce=00000000-1111-2222-3333-444444444444",
    )
    # If we change nonce without re-signing, the signature won't match.
    # This confirms the request truly requires AccessKeySecret signing.
    post_form("changed nonce, no re-sign", body_b)

    banner("TEST C: Decode original CaptchaVerifyParam → inspect")
    # Pull out the JSON inside CaptchaVerifyParam to see what the frontend
    # actually sends, so we know what shape `captcha_verify_param` should be
    # after a successful Verify (to feed into chat.z.ai).
    qs = urllib.parse.parse_qs(ORIGINAL_VERIFY_BODY)
    cvp_raw = qs["CaptchaVerifyParam"][0]
    print("CaptchaVerifyParam (decoded JSON):")
    print(cvp_raw[:500] + ("..." if len(cvp_raw) > 500 else ""))
    print()

    banner("INTERPRETATION")
    print(
        "If TEST A returned a securityToken / 'Verified': true → REPLAY WORKS.\n"
        "If TEST A returned 'CertifyId expired/invalid' → certifyId is one-shot.\n"
        "If TEST A returned 'signature' error → timestamp window check (rare for\n"
        "    Aliyun OpenAPI; usually 15 min skew is allowed).\n"
        "TEST B should always 401 — that proves the only thing protecting Verify\n"
        "    against forgery is the AccessKeySecret signature, not the body."
    )


if __name__ == "__main__":
    main()
