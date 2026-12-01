#!/usr/bin/env python3
"""Build .env from a saved chat.z.ai curl capture.

The JWT rotates about hourly, so the practical workflow is:

    # in DevTools: any chat.z.ai request -> Copy as cURL -> save to a file
    python fill_env.py captures/curl-2026-12-01.txt
    # or, pipe it:  pbpaste | python fill_env.py -

Everything else (user id, device id, cookies, model, frontend version) is
parsed from the same capture, so a fresh curl keeps the whole client working.
"""

import argparse
import base64
import json
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

DEFAULT_OUT = Path(__file__).resolve().parent / ".env"

CURL_RE = re.compile(r"^curl\s", re.M)
# Matches both `curl 'https://…'` and `curl --url 'https://…'` in one go.
URL_RE = re.compile(r"(?P<url>https?://[^'\"\s]+)")
HDR_RE = re.compile(r"-H\s+'([^:']+):\s*([^']*)'")
COOKIE_RE = re.compile(r"(?:-b|--cookie)\s+'([^']*)'")
DATA_RE = re.compile(r"--data-raw\s+'((?:[^'\\]|\\.)*)'", re.S)


def split_blocks(text: str) -> list[str]:
    # Split *before* each `curl` so URL_RE can still see the command name.
    return [b for b in re.split(r"(?m)^(?=curl\s)", text) if b.strip()]


def parse_block(block: str) -> dict:
    out: dict = {"headers": {}, "cookies": {}, "body": None, "url": ""}

    m = URL_RE.search(block)
    if m:
        out["url"] = m.group("url")

    for k, v in HDR_RE.findall(block):
        out["headers"][k.strip().lower()] = v.strip()

    m = COOKIE_RE.search(block)
    if m:
        for part in m.group(1).split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                out["cookies"][k.strip()] = v.strip()

    m = DATA_RE.search(block)
    if m:
        raw = m.group(1).replace("\\'", "'").replace("\\n", "\n")
        try:
            out["body"] = json.loads(raw)
        except json.JSONDecodeError:
            out["body"] = None

    return out


def jwt_claims(jwt: str) -> dict:
    try:
        payload = jwt.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


def jwt_exp(jwt: str) -> tuple[int | None, str]:
    """Return (exp_epoch, iso_exp) for a JWT, or (None, '')."""
    exp = jwt_claims(jwt).get("exp")
    if exp:
        import datetime as _dt
        return exp, _dt.datetime.utcfromtimestamp(exp).strftime("%Y-%m-%d %H:%M:%S UTC")
    return None, ""


def extract(text: str) -> dict:
    blocks = [parse_block(b) for b in split_blocks(text)]

    bearer = ""
    user_id = ""
    device_id = ""
    fe_version = ""
    region = "overseas"
    model = ""
    cookies: dict[str, str] = {}
    captcha = ""

    for b in blocks:
        h = b["headers"]
        auth = h.get("authorization", "")
        if auth.lower().startswith("bearer ") and not bearer:
            bearer = auth[7:].strip()

        q = parse_qs(urlparse(b["url"]).query)
        if not user_id and q.get("user_id"):
            user_id = q["user_id"][0]
        if not bearer and q.get("token"):
            bearer = q["token"][0]

        device_id = device_id or h.get("x-device-id", "")
        fe_version = fe_version or h.get("x-fe-version", "")
        region = h.get("x-region", region) or region

        body = b["body"] or {}
        if not model and isinstance(body, dict):
            model = body.get("model") or ""
            if isinstance(body.get("chat"), dict):
                models = body["chat"].get("models") or []
                if models and not model:
                    model = models[0]
            if body.get("captcha_verify_param"):
                captcha = body["captcha_verify_param"]

        cookies.update(b["cookies"])

    if cookies.get("token"):
        bearer = bearer or cookies["token"]
    if not user_id and bearer:
        user_id = jwt_claims(bearer).get("id", "")

    cookie_str = "; ".join(f"{k}={v}" for k, v in cookies.items() if k != "token")

    return {
        "ZAI_BEARER": bearer,
        "ZAI_USER_ID": user_id,
        "ZAI_DEVICE_ID": device_id,
        "ZAI_MODEL": model,
        "ZAI_FE_VERSION": fe_version,
        "ZAI_REGION": region,
        "ZAI_COOKIE": cookie_str,
        "ZAI_CAPTCHA": captcha,
    }


def quote_env(value: str) -> str:
    if re.search(r"[\s$`'\"\\]", value):
        return "'" + value.replace("'", "'\\''") + "'"
    return value


def render(values: dict) -> str:
    lines = []
    for key, value in values.items():
        if key == "ZAI_CAPTCHA":
            lines.append("")
            lines.append("# Optional: paste a fresh captcha_verify_param for debugging")
        lines.append(f"{key}={quote_env(value or '')}")
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("capture", help="curl capture file, or - for stdin")
    ap.add_argument("-o", "--out", default=str(DEFAULT_OUT), help="output .env path")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    text = sys.stdin.read() if args.capture == "-" else Path(args.capture).read_text()

    values = extract(text)
    missing = [k for k in ("ZAI_BEARER", "ZAI_USER_ID") if not values[k]]
    if missing:
        sys.exit(f"Could not parse {', '.join(missing)} from the capture. "
                 f"Grab a request from chat.z.ai (New Chat / any message) and retry.")

    Path(args.out).write_text(render(values))

    if not args.quiet:
        exp, exp_iso = jwt_exp(values["ZAI_BEARER"])
        print(f"wrote {args.out}")
        print(f"  model        {values['ZAI_MODEL'] or '<unset>'}")
        print(f"  user_id      {values['ZAI_USER_ID']}")
        print(f"  device_id    {values['ZAI_DEVICE_ID'] or '<unset>'}")
        print(f"  fe_version   {values['ZAI_FE_VERSION'] or '<unset>'}")
        print(f"  region       {values['ZAI_REGION']}")
        print(f"  cookies      {len(values['ZAI_COOKIE'].split('; ')) if values['ZAI_COOKIE'] else 0}")
        if exp_iso:
            import time as _t
            left = exp - int(_t.time())
            state = f"expires in {left // 60}m" if left > 0 else "EXPIRED"
            print(f"  token        {exp_iso} ({state})")


if __name__ == "__main__":
    main()
