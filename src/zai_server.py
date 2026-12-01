#!/usr/bin/env python3
"""
OpenAI-compatible server backed by chat.z.ai (GLM-5.4 / GLM-5.3) via Playwright.

Features:
- Persistent Chromium session (warm browser across requests).
- SSE streaming with phase splitting (thinking → reasoning_content, answer → content).
- Tool calling via prompt-injection (Cline / Cursor / Continue compatible):
    * `tools` in request → injected as system instructions.
    * `<tool_call>{"name":..,"arguments":..}</tool_call>` blocks parsed mid-stream
      and emitted as OpenAI `delta.tool_calls`.
    * `role:"tool"` messages from client converted back to text.

Run:
    source .venv/bin/activate
    python zai_server.py

Plug into Cline / Continue / any OpenAI-compatible client:
    base_url:  http://localhost:8088/v1
    api_key:   anything
    model:     glm-5.3
"""

import asyncio
import json
import re
import time
import uuid
from contextlib import asynccontextmanager

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from playwright.async_api import async_playwright

import zai_client


import os

DEBUG = os.environ.get("ZAI_DEBUG", "0") == "1"

USER_AGENT = zai_client.UA


def debug(label: str, payload):
    if not DEBUG:
        return
    if isinstance(payload, (dict, list)):
        s = json.dumps(payload, ensure_ascii=False)[:2000]
    else:
        s = str(payload)[:2000]
    print(f"[debug] {label}: {s}", flush=True)


class _CaptchaRejected(RuntimeError):
    """z.ai refused the replayed captcha (its verify token is one-shot)."""

    def __init__(self, error):
        super().__init__(json.dumps(error, ensure_ascii=False)[:500])
        self.error = error if isinstance(error, dict) else {}


class _TokenExpired(RuntimeError):
    """The account JWT expired; the caller should switch to a guest session."""


# Stealth shim for the capture browser. The Aliyun traceless captcha flags
# `navigator.webdriver`; real Chrome (channel="chrome") + these patches pass
# it, while bundled headless Chromium escalates to the PUZZLE slider.
STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
window.chrome = window.chrome || {runtime: {}};
"""

# captcha_error_type values z.ai returns in-stream when it refuses a captcha.
# The verify token is one-shot, so any of these means "capture again".
CAPTCHA_ERRORS = {
    "missing_param", "verify_failed", "expired", "invalid_param", "no_captcha",
}

CAPTURE_TIMEOUT = int(os.environ.get("ZAI_CAPTURE_TIMEOUT", "90"))


class ZaiSession:
    """Capture-and-replay strategy for the current z.ai frontend (prod-fe-1.2.5x).

    Per request:
      1. Fresh BrowserContext in the shared browser, seeded with the .env
         session cookies + JWT, with `last_selected_agent_model` preset.
      2. Dismiss the announcement dialog and pick the model in the composer
         menu — a chat created for another model rejects replays with 403.
      3. Type a placeholder and submit; intercept /api/v2/chat/completions to
         steal the freshly minted `captcha_verify_param`, then abort it.
      4. Replay through httpx with the real prompt and a recomputed signature.
      5. On captcha rejection, capture again and retry. A 403 (model not
         available) falls back to the default model.

    A fresh context per request matters: a long-lived one gets flagged by the
    Aliyun captcha SDK after a few solves.
    """

    OVERLAY = '[data-slot="dialog-overlay"]'

    def __init__(self, headless: bool = True):
        self.headless = headless
        self.playwright = None
        self.browser = None
        self.lock = asyncio.Lock()
        self.guest_mode = False

    @staticmethod
    def _token_expired() -> bool:
        exp = zai_client.decode_jwt(zai_client.BEARER).get("exp")
        return bool(exp) and exp < time.time() + 5

    async def _use_guest(self) -> None:
        try:
            token, user_id = await asyncio.to_thread(zai_client.mint_guest_session)
            if not token:
                raise RuntimeError("empty guest token")
            zai_client.set_guest(token, user_id)
            self.guest_mode = True
            print("[zai] using guest session (glm-5.3-flash)", flush=True)
        except Exception as e:
            print(f"[zai] guest session failed: {type(e).__name__}: {e}", flush=True)

    async def start(self):
        if not zai_client.BEARER:
            print("[zai] ZAI_BEARER is empty — copy .env.example to .env", flush=True)
        exp = zai_client.decode_jwt(zai_client.BEARER).get("exp")
        if exp:
            left = int(exp - time.time())
            state = f"{left // 60}m left" if left > 0 else "EXPIRED (run: python fill_env.py <curl-file>)"
            print(f"[zai] token {state}", flush=True)

        self.playwright = await async_playwright().start()
        channel = os.environ.get("ZAI_BROWSER_CHANNEL", "chrome").strip() or None
        args = [
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        try:
            self.browser = await self.playwright.chromium.launch(
                headless=self.headless, channel=channel, args=args
            )
        except Exception as e:
            if not channel:
                raise
            print(
                f"[zai] channel={channel} unavailable ({e}); falling back to "
                f"bundled chromium — captcha will likely escalate to a slider",
                flush=True,
            )
            self.browser = await self.playwright.chromium.launch(
                headless=self.headless, args=args
            )
        print(
            f"[zai] browser ready (headless={self.headless}, "
            f"channel={channel or 'bundled'})",
            flush=True,
        )

    async def stop(self):
        if self.browser:
            try:
                await self.browser.close()
            except Exception:
                pass
        if self.playwright:
            try:
                await self.playwright.stop()
            except Exception:
                pass

    @staticmethod
    def _token_cookies() -> list[dict]:
        if not zai_client.BEARER:
            return []
        return [
            {
                "name": "token",
                "value": zai_client.BEARER,
                "domain": domain,
                "path": "/",
                "secure": True,
                "sameSite": "Lax",
            }
            for domain in ("chat.z.ai", ".z.ai")
        ]

    @staticmethod
    def _env_cookies() -> list[dict]:
        out: list[dict] = []
        for part in (zai_client.COOKIE or "").split(";"):
            if "=" not in part:
                continue
            name, value = part.split("=", 1)
            name, value = name.strip(), value.strip()
            if not name or name == "token":
                continue
            out.append({
                "name": name,
                "value": value,
                "domain": ".z.ai",
                "path": "/",
                "secure": True,
                "sameSite": "Lax",
            })
        return out

    async def _seed_cookies(self, context, include_env: bool = True) -> None:
        # One at a time: a single stale/invalid cookie shouldn't drop the rest.
        # Guest sessions get only the token cookie — the .env jar belongs to
        # the (expired) account session.
        cookies = self._token_cookies()
        if include_env:
            cookies += self._env_cookies()
        for cookie in cookies:
            try:
                await context.add_cookies([cookie])
            except Exception:
                pass

    @staticmethod
    def _model_init_script(model: str) -> str:
        # Runs before app JS so the composer boots on the requested model
        # instead of the account default (x-preview-l / GLM-5.4).
        ui_model = zai_client.to_ui_model(model)
        return (
            "try { localStorage.setItem('last_selected_agent_model', "
            "JSON.stringify([" + json.dumps(ui_model) + "])); } catch (e) {}"
        )

    async def _dismiss_overlays(self, page) -> None:
        for _ in range(5):
            try:
                present = await page.evaluate(
                    "(sel) => !!document.querySelector(sel)", self.OVERLAY
                )
            except Exception:
                return
            if not present:
                return
            try:
                await page.keyboard.press("Escape")
            except Exception:
                pass
            await asyncio.sleep(0.3)
            try:
                await page.evaluate(
                    "(sel) => document.querySelector(sel)?.remove()", self.OVERLAY
                )
            except Exception:
                pass
            await asyncio.sleep(0.3)

    async def _select_model(self, page, model: str) -> None:
        """Pick `model` in the composer menu so the chat is created for it.

        The menu's data-values are not the public API ids: Flash is
        `x-preview-l` there. Selecting by data-value alone breaks whenever the
        FE renames an entry, so fall back to clicking the visible label.
        """
        ui_model = zai_client.to_ui_model(model)
        label = zai_client.UI_MODEL_LABELS.get(ui_model, ui_model)
        try:
            trigger = page.locator('button:has-text("GLM-")').first
            if not await trigger.is_visible():
                print("[zai] model selector not visible; keeping preset", flush=True)
                return
            await trigger.click(timeout=5000)
            item = page.locator(
                f'button[aria-label="model-item"][data-value="{ui_model}"]'
            ).first
            try:
                await item.wait_for(state="visible", timeout=4000)
                await item.click(timeout=4000)
            except Exception:
                print(
                    f"[zai] data-value {ui_model!r} not found; "
                    f"clicking label {label!r}",
                    flush=True,
                )
                by_text = page.get_by_text(label, exact=True).first
                await by_text.wait_for(state="visible", timeout=4000)
                await by_text.click(timeout=4000)
            print(f"[zai] selected model {model} (ui={ui_model})", flush=True)
            await asyncio.sleep(0.4)
        except Exception as e:
            print(
                f"[zai] model select skipped ({type(e).__name__}: {e}); "
                f"keeping preset",
                flush=True,
            )

    async def _capture_captcha(self, model: str | None) -> dict:
        """Open a fresh context, submit a placeholder, return captcha + metadata.

        `model=None` (guest mode) keeps the UI default and skips model selection.
        """
        from urllib.parse import parse_qs, urlparse

        last_err: Exception | None = None
        for attempt in range(1, 3):
            context = await self.browser.new_context(
                user_agent=zai_client.UA,
                viewport={"width": 1280, "height": 900},
                locale="en-US",
                timezone_id="Asia/Saigon",
            )
            await self._seed_cookies(context, include_env=not self.guest_mode)
            page = await context.new_page()
            scripts = [STEALTH_JS]
            if model:
                scripts.append(self._model_init_script(model))
            for script in scripts:
                try:
                    await page.add_init_script(script)
                except Exception:
                    pass

            captured: dict = {}
            captured_event = asyncio.Event()

            async def on_route(route):
                req = route.request
                if "/api/v2/chat/completions" not in req.url:
                    try:
                        await route.continue_()
                    except Exception:
                        pass
                    return
                try:
                    body = json.loads(req.post_data or "{}")
                except Exception:
                    body = {}
                if not body.get("captcha_verify_param"):
                    captured["no_captcha"] = True
                    captured_event.set()
                    try:
                        await route.abort()
                    except Exception:
                        pass
                    return
                qs = parse_qs(urlparse(req.url).query)
                captured.update(
                    captcha=body["captcha_verify_param"],
                    chat_id=body.get("chat_id"),
                    timestamp=qs.get("timestamp", [""])[0],
                    requestId=qs.get("requestId", [""])[0],
                    user_id=qs.get("user_id", [""])[0],
                    query={k: v[0] for k, v in qs.items()},
                    body=body,
                    headers=dict(req.headers),
                )
                captured_event.set()
                try:
                    await route.abort()
                except Exception:
                    pass

            try:
                await page.route("**/api/v2/chat/completions*", on_route)
                await page.goto(
                    "https://chat.z.ai/", wait_until="domcontentloaded", timeout=45000
                )
                await page.wait_for_selector("#chat-input", timeout=45000)
                await asyncio.sleep(2.0)
                await self._dismiss_overlays(page)
                if model:
                    await self._select_model(page, model)
                await self._dismiss_overlays(page)

                try:
                    await page.click("#chat-input", timeout=15000)
                except Exception:
                    await page.focus("#chat-input")
                await page.fill("#chat-input", "_")
                await page.press("#chat-input", "Enter")
                await asyncio.wait_for(captured_event.wait(), timeout=CAPTURE_TIMEOUT)

                if not captured.get("captcha"):
                    raise RuntimeError(
                        "frontend sent no captcha — the session may have expired; "
                        "refresh .env with: python fill_env.py <curl-file>"
                    )

                cookies = await context.cookies()
                token_now = next(
                    (
                        c["value"]
                        for c in cookies
                        if c["name"] == "token"
                        and c["domain"] in ("chat.z.ai", ".z.ai")
                    ),
                    None,
                )
                # Only persist rotations of the *account* token; a guest
                # session must not overwrite ZAI_BEARER in .env.
                if token_now and not self.guest_mode and zai_client.set_bearer(token_now):
                    print("[zai] persisted rotated token", flush=True)
                return captured
            except Exception as e:
                last_err = e
                print(
                    f"[zai] capture attempt {attempt}/2 failed: "
                    f"{type(e).__name__}: {e}",
                    flush=True,
                )
                if attempt == 2:
                    try:
                        await page.screenshot(
                            path="/tmp/zai_capture_fail.png", full_page=True
                        )
                        print(
                            "[zai] screenshot saved: /tmp/zai_capture_fail.png",
                            flush=True,
                        )
                    except Exception:
                        pass
                    try:
                        print(f"[zai] failed page url={page.url!r}", flush=True)
                    except Exception:
                        pass
            finally:
                try:
                    await context.close()
                except Exception:
                    pass

        raise RuntimeError(f"capture_captcha failed after retries: {last_err}")

    @staticmethod
    def _retryable_error(err) -> bool:
        if not isinstance(err, dict):
            return False
        if err.get("captcha_error_type") in CAPTCHA_ERRORS:
            return True
        # 403 = model gated for this plan; MODEL_CONCURRENCY_LIMIT = that model
        # is busy. Both are worth retrying against a different model.
        return err.get("code") in (403, "MODEL_CONCURRENCY_LIMIT")

    async def _replay_stream(self, query, headers, body, prompt, attempt):
        """POST the replay; raises _CaptchaRejected before yielding anything."""
        raw_tap_path = os.environ.get("ZAI_RAW_TAP")
        raw_tap = open(raw_tap_path, "a") if raw_tap_path else None
        chunk_count = 0
        answer_len = 0
        pending: list[str] = []
        decided = False

        if raw_tap:
            raw_tap.write(
                f"\n===== attempt={attempt} prompt={prompt[:200]!r} =====\n"
            )
            raw_tap.flush()

        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(180, connect=20)) as client:
                async with client.stream(
                    "POST",
                    "https://chat.z.ai/api/v2/chat/completions",
                    params=query,
                    headers=headers,
                    json=body,
                ) as resp:
                    if resp.status_code != 200:
                        text = (await resp.aread()).decode("utf-8", errors="replace")
                        if resp.status_code == 401 or "ACCESS_TOKEN_EXPIRED" in text:
                            raise _TokenExpired(text[:300])
                        raise RuntimeError(
                            f"replay HTTP {resp.status_code}: {text[:500]}"
                        )
                    print("[zai] replay HTTP 200", flush=True)

                    async for line in resp.aiter_lines():
                        if not line:
                            continue
                        chunk_count += 1

                        # Hold output until the first data line says whether the
                        # server accepted the captcha (so failures never reach
                        # the client).
                        if not decided:
                            pending.append(line)
                            if line.startswith("data: "):
                                payload = line[6:].strip()
                                if payload == "[DONE]":
                                    decided = True
                                else:
                                    try:
                                        obj = json.loads(payload)
                                    except json.JSONDecodeError:
                                        obj = None
                                    d = obj.get("data") if isinstance(obj, dict) else None
                                    if isinstance(d, dict) and "error" in d:
                                        err = d["error"]
                                        if self._retryable_error(err):
                                            raise _CaptchaRejected(err)
                                        decided = True
                                    else:
                                        decided = True
                            if decided:
                                for pl in pending:
                                    yield pl + "\n\n"
                                pending = []
                            continue

                        if chunk_count <= 3:
                            print(
                                f"[zai] chunk #{chunk_count}: {line[:200]!r}",
                                flush=True,
                            )
                        if raw_tap and line.startswith("data: "):
                            try:
                                obj = json.loads(line[6:])
                                d = obj.get("data") or {}
                                if isinstance(d, dict) and d.get("phase") == "answer":
                                    delta = d.get("delta_content") or ""
                                    if delta:
                                        answer_len += len(delta)
                                        raw_tap.write(delta)
                                        raw_tap.flush()
                            except Exception:
                                pass
                        yield line + "\n\n"

                    if not decided and pending:
                        for pl in pending:
                            yield pl + "\n\n"

                    print(
                        f"[zai] stream done ({chunk_count} lines, "
                        f"answer_len={answer_len})",
                        flush=True,
                    )
        finally:
            if raw_tap:
                raw_tap.write(
                    f"\n----- end (lines={chunk_count}, "
                    f"answer_len={answer_len}) -----\n"
                )
                raw_tap.close()

    async def chat_stream(self, prompt: str, model: str | None = None):
        """Stream z.ai SSE chunks for `prompt`, retrying captcha/model failures.

        Model order: requested model first, then the other supported ones —
        free-plan capacity errors and plan gating are per-model. If the account
        JWT has expired (z.ai has no refresh endpoint), the session falls back
        to an anonymous guest token and keeps the UI-default model.

        Never raises for expected failures: emits a synthetic z.ai-style error
        chunk so the format translators can surface it to the client.
        """
        async with self.lock:
            requested = zai_client.normalize_model(model)
            model_queue = [requested] + [
                m for m in zai_client.SUPPORTED_MODELS if m != requested
            ]
            print(
                f"[zai] prompt ({len(prompt)} chars, model={requested}): "
                f"{prompt[:120]!r}",
                flush=True,
            )
            captcha_budget = max(1, int(os.environ.get("ZAI_CAPTCHA_RETRIES", "3")))
            max_rounds = captcha_budget + 2 * len(model_queue)
            last_err: Exception | None = None

            if self._token_expired():
                await self._use_guest()

            try:
                rounds = 0
                while model_queue and captcha_budget > 0 and rounds < max_rounds:
                    rounds += 1
                    # A long-running server can outlive its JWT; switch to a
                    # guest session before the capture page rejects the cookie.
                    if not self.guest_mode and self._token_expired():
                        await self._use_guest()
                    zai_model = model_queue[0]
                    # Guest sessions can't select account-gated models; keep
                    # whatever the page captured (x-preview-l / GLM-5.2 Max).
                    capture_model = (
                        None if self.guest_mode else zai_client.to_ui_model(zai_model)
                    )

                    captured = await self._capture_captcha(capture_model)
                    print(
                        f"[zai] captcha captured ts={captured['timestamp']} "
                        f"req={captured['requestId'][:8]} chat={captured['chat_id']} "
                        f"model={captured['body'].get('model')}",
                        flush=True,
                    )

                    body = json.loads(json.dumps(captured["body"]))
                    msgs = body.get("messages") or []
                    for msg in reversed(msgs):
                        if isinstance(msg, dict) and msg.get("role") == "user":
                            msg["content"] = prompt
                            break
                    # Prefill a <tool_call> block when tools are active so GLM
                    # emits the JSON instead of a chatty preamble.
                    if "<tool_call>" in prompt:
                        msgs.append({"role": "assistant", "content": "<tool_call>\n"})
                    body["signature_prompt"] = prompt
                    body["id"] = str(uuid.uuid4())
                    body["current_user_message_id"] = str(uuid.uuid4())
                    body["current_user_message_parent_id"] = str(uuid.uuid4())
                    if capture_model is not None:
                        # z.ai accepts the composer data-value, not our public id.
                        body["model"] = capture_model

                    ts = int(captured["timestamp"])
                    req_id = captured["requestId"]
                    user_id = captured["user_id"] or zai_client.USER_ID
                    sig = zai_client.compute_signature(req_id, ts, user_id, prompt)

                    query = dict(captured["query"])
                    if zai_client.BEARER:
                        query["token"] = zai_client.BEARER
                    # The query blob is browser telemetry; keep it consistent
                    # with the prompt that was actually signed.
                    query["signature_timestamp"] = str(ts)

                    h = captured.get("headers") or {}
                    # Prefer the cookie jar the browser used for this capture
                    # (it carries the freshly rotated token); fall back to .env.
                    cookie_header = h.get("cookie") or ""
                    if not cookie_header:
                        cookie_header = f"token={zai_client.BEARER}"
                        if zai_client.COOKIE and not self.guest_mode:
                            cookie_header += f"; {zai_client.COOKIE}"
                    headers = {
                        "accept": "*/*",
                        "accept-language": "en-US",
                        "authorization": f"Bearer {zai_client.BEARER}",
                        "content-type": "application/json",
                        "cookie": cookie_header,
                        "origin": "https://chat.z.ai",
                        "referer": f"https://chat.z.ai/c/{captured.get('chat_id', '')}",
                        "user-agent": zai_client.UA,
                        "x-device-id": h.get("x-device-id", zai_client.DEVICE_ID),
                        "x-fe-version": h.get("x-fe-version", zai_client.FE_VERSION),
                        "x-region": h.get("x-region", zai_client.REGION),
                        "x-signature": sig,
                    }

                    print(f"[zai] replay POST sig={sig[:16]}…", flush=True)
                    try:
                        async for line in self._replay_stream(
                            query, headers, body, prompt, rounds
                        ):
                            yield line
                        return
                    except _TokenExpired as e:
                        if self.guest_mode:
                            raise
                        print(
                            f"[zai] account token expired ({e}); "
                            f"switching to guest session",
                            flush=True,
                        )
                        await self._use_guest()
                        continue
                    except _CaptchaRejected as e:
                        last_err = e
                        code = e.error.get("code")
                        if code == "MODEL_CONCURRENCY_LIMIT" and self.guest_mode:
                            # Guest captures keep the page's default model, so
                            # swapping the queue entry wouldn't change the
                            # replay body — just retry the capture.
                            captcha_budget -= 1
                            print(
                                f"[zai] {code} (guest); "
                                f"{captcha_budget} retries left",
                                flush=True,
                            )
                        elif code in (403, "MODEL_CONCURRENCY_LIMIT"):
                            model_queue.pop(0)
                            print(
                                f"[zai] {code} for {zai_model}; "
                                f"{'trying next model' if model_queue else 'no models left'}",
                                flush=True,
                            )
                        else:
                            captcha_budget -= 1
                            print(
                                f"[zai] captcha rejected ({e}); "
                                f"{captcha_budget} retries left",
                                flush=True,
                            )
            except Exception as e:
                last_err = e

            print(f"[zai] giving up: {last_err}", flush=True)
            err = (
                last_err.error
                if isinstance(last_err, _CaptchaRejected)
                else {"code": "ZAI_UPSTREAM_ERROR", "detail": str(last_err)[:500]}
            )
            if self.guest_mode:
                err.setdefault("session", "guest")
            yield (
                "data: "
                + json.dumps({"data": {"error": err, "done": True}}, ensure_ascii=False)
                + "\n\n"
            )
            yield "data: [DONE]\n\n"


# ---------- Tool calling: prompt template + parser ----------

TOOL_SYSTEM_TEMPLATE = """You have access to the following tools. Use them when they help answer the user's request.

{tools_json}

# Tool call format (CRITICAL — follow exactly)

To call a tool, emit a block in this exact form:

<tool_call>
{{"name": "<tool_name>", "arguments": {{<json arguments>}}}}
</tool_call>

You MAY write one short sentence of explanation before the block, but you MUST
then emit the <tool_call> block in the SAME response. Never end your turn with
only an explanation when a tool is needed — an explanation by itself does nothing
and the user's request will stall. If you say you are about to do something,
include the <tool_call> that actually does it, right after.

# Examples

User asks: "What's the weather in Tokyo?"
Correct response:
<tool_call>
{{"name": "get_weather", "arguments": {{"city": "Tokyo"}}}}
</tool_call>

User asks: "Add 3 and 5"
Correct response (a short preamble is allowed, but the block is REQUIRED):
Let me add those.
<tool_call>
{{"name": "add", "arguments": {{"a": 3, "b": 5}}}}
</tool_call>

# Rules
- Open with literally `<tool_call>` and close with literally `</tool_call>`. Do not use parentheses, code fences, or any other wrapper.
- Do NOT write `({{"name": ...}})`, `\\\\boxed{{...}}`, or any other format.
- `arguments` MUST be valid JSON matching the tool's parameter schema.
- To call multiple tools in one turn, emit multiple <tool_call> blocks back-to-back.
- After tool results are returned to you, continue the conversation normally without any <tool_call> wrapper.
- If no tool is needed, answer the user directly with no <tool_call> block.
"""


def build_tool_system_prompt(tools: list[dict]) -> str:
    """Convert OpenAI `tools` array into a system instruction GLM can follow."""
    simplified = []
    for t in tools:
        if t.get("type") != "function":
            continue
        fn = t.get("function", {})
        simplified.append({
            "name": fn.get("name"),
            "description": fn.get("description", ""),
            "parameters": fn.get("parameters", {}),
        })
    return TOOL_SYSTEM_TEMPLATE.format(
        tools_json=json.dumps(simplified, indent=2, ensure_ascii=False)
    )


# Match a complete <tool_call>...</tool_call> block (DOTALL so newlines inside JSON work)
TOOL_CALL_RE = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL)

# GLM sometimes emits a raw {"name": ..., "arguments": ...} object instead of
# wrapping it in <tool_call>. Detect that so the call still routes correctly.
NAKED_TOOL_START = re.compile(r'\{\s*"name"\s*:')


def _scan_balanced_json(s: str, start: int) -> int:
    """Return index AFTER the matching `}` for the JSON object at s[start]='{',
    or -1 if incomplete (or invalid up to current point). Tracks string + escape state."""
    if start >= len(s) or s[start] != '{':
        return -1
    depth = 0
    i = start
    in_string = False
    escape = False
    while i < len(s):
        ch = s[i]
        if escape:
            escape = False
        elif in_string:
            if ch == '\\':
                escape = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    return i + 1
        i += 1
    return -1


def _is_partial_naked_tool(s: str) -> bool:
    """True if `s` could grow into `{<ws>"name"<ws>:` (used to hold back partial tails)."""
    if not s.startswith('{'):
        return False
    i = 1
    while i < len(s) and s[i] in ' \t\n\r':
        i += 1
    if i >= len(s):
        return True
    target = '"name"'
    j = 0
    while i < len(s) and j < len(target):
        if s[i] != target[j]:
            return False
        i += 1
        j += 1
    if i >= len(s):
        return True
    while i < len(s) and s[i] in ' \t\n\r':
        i += 1
    return i >= len(s) or s[i] == ':'


def messages_to_prompt(messages: list[dict], tools: list[dict] | None) -> str:
    """Collapse OpenAI messages array (with optional tools) into a single prompt.
    Handles role:"tool" messages by formatting them as observation text.
    """
    parts: list[str] = []

    # Inject tool system prompt as the FIRST system block, before user-provided system.
    if tools:
        parts.append(f"[System instructions]\n{build_tool_system_prompt(tools)}")

    for m in messages:
        role = m.get("role", "user")
        content = m.get("content", "")
        if isinstance(content, list):
            content = "".join(
                c.get("text", "")
                for c in content
                if isinstance(c, dict) and c.get("type") == "text"
            )
        content = content or ""

        if role == "system":
            parts.append(f"[System instructions]\n{content}")
        elif role == "user":
            parts.append(f"[User]\n{content}")
        elif role == "assistant":
            # If the assistant previously called tools, render them so GLM has full context.
            tcs = m.get("tool_calls") or []
            chunks = []
            if content:
                chunks.append(content)
            for tc in tcs:
                fn = tc.get("function", {})
                args = fn.get("arguments", "{}")
                if isinstance(args, dict):
                    args = json.dumps(args, ensure_ascii=False)
                chunks.append(
                    f'<tool_call>\n{{"name": "{fn.get("name", "")}", "arguments": {args}}}\n</tool_call>'
                )
            parts.append(f"[Assistant]\n" + "\n".join(chunks))
        elif role == "tool":
            tool_name = m.get("name") or m.get("tool_call_id", "tool")
            parts.append(f"[Tool result: {tool_name}]\n{content}")
        else:
            parts.append(f"[{role}]\n{content}")

    return "\n\n".join(parts)


# ---------- z.ai SSE → OpenAI SSE translation ----------

def make_openai_chunk(
    completion_id: str,
    model: str,
    *,
    content: str | None = None,
    reasoning: str | None = None,
    tool_calls: list[dict] | None = None,
    finish_reason: str | None = None,
    usage: dict | None = None,
) -> str:
    delta: dict = {}
    if content is not None:
        delta["content"] = content
    if reasoning is not None:
        delta["reasoning_content"] = reasoning
    if tool_calls is not None:
        delta["tool_calls"] = tool_calls
    obj = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if usage is not None:
        obj["usage"] = usage
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


class ContentStreamParser:
    """Buffers `delta.content` chunks and emits a stream of events:
      ('text', str)       — plain content to forward
      ('tool_call', dict) — a fully parsed OpenAI-shape tool_call (only if tools enabled)
      ('reasoning', str)  — text that was inside <think>...</think> (re-routed to reasoning_content)

    Handles two tag types simultaneously:
      <think>...</think>      — stripped from content, surfaced as reasoning
      <tool_call>...</tool_call> — parsed into tool_call objects (only when has_tools)

    The parser holds back any tail that could be a partial opening tag so we never
    emit `<` prematurely as content.
    """

    THINK_OPEN = "<think>"
    THINK_CLOSE = "</think>"
    TOOL_OPEN = "<tool_call>"
    TOOL_CLOSE = "</tool_call>"

    def __init__(self, has_tools: bool):
        self.has_tools = has_tools
        self.buf = ""
        self.in_think = False
        self.index = 0
        self.had_tool_call = False
        # Tags we need to watch for at buf start (mode-dependent)
        self._open_tags = (self.THINK_OPEN, self.TOOL_OPEN) if has_tools else (self.THINK_OPEN,)
        self._max_open_len = max(len(t) for t in self._open_tags)
        self._max_close_len = max(len(self.THINK_CLOSE), len(self.TOOL_CLOSE) if has_tools else 0)

    def _safe_emit_len(self, end_marker_len: int) -> int:
        """How many leading chars of buf are safe to emit (won't accidentally split a tag)."""
        # Hold back enough chars at the tail to detect any partial open/close marker.
        hold = self._max_open_len if not self.in_think else end_marker_len
        if len(self.buf) <= hold:
            return 0
        # Also hold back any growing tail that matches the start of a tag.
        candidates = self._open_tags if not self.in_think else (self.THINK_CLOSE,)
        for i in range(min(hold, len(self.buf)), 0, -1):
            tail = self.buf[-i:]
            if any(t.startswith(tail) for t in candidates):
                return len(self.buf) - i
        return len(self.buf) - hold

    def feed(self, text: str):
        self.buf += text
        while True:
            if self.in_think:
                close_idx = self.buf.find(self.THINK_CLOSE)
                if close_idx == -1:
                    n = self._safe_emit_len(len(self.THINK_CLOSE))
                    if n > 0:
                        yield ("reasoning", self.buf[:n])
                        self.buf = self.buf[n:]
                    return
                if close_idx > 0:
                    yield ("reasoning", self.buf[:close_idx])
                self.buf = self.buf[close_idx + len(self.THINK_CLOSE):]
                self.in_think = False
                continue

            # Find earliest opening tag, including orphan </think>
            # (GLM sometimes leaks </think> mid-text when z.ai switches phase).
            think_idx = self.buf.find(self.THINK_OPEN)
            close_idx = self.buf.find(self.THINK_CLOSE)
            tool_idx = self.buf.find(self.TOOL_OPEN) if self.has_tools else -1
            # Orphan </tool_call>: with assistant prefill the opening tag lives in
            # the prompt, so the model's output ends with a lone closing tag after
            # the JSON. Swallow it like an orphan </think>.
            tool_close_idx = self.buf.find(self.TOOL_CLOSE) if self.has_tools else -1
            # Naked JSON fallback: GLM sometimes emits {"name":..,"arguments":..}
            # without the <tool_call> wrapper. Scan for that pattern when tools enabled.
            naked_idx = -1
            if self.has_tools:
                m = NAKED_TOOL_START.search(self.buf)
                if m:
                    naked_idx = m.start()

            indices = [(i, kind) for i, kind in [
                (think_idx, "think"),
                (tool_idx, "tool"),
                (naked_idx, "naked_tool"),
                (close_idx, "orphan_close"),
                (tool_close_idx, "orphan_tool_close"),
            ] if i != -1]
            if not indices:
                # Hold back enough chars that a partial </think> at the tail won't leak
                hold_close = max(self._safe_emit_len(0), 0)
                # Also hold back if buf tail could still be a partial </think>
                for i in range(min(len(self.THINK_CLOSE), len(self.buf)), 0, -1):
                    tail = self.buf[-i:]
                    if self.THINK_CLOSE.startswith(tail):
                        hold_close = min(hold_close, len(self.buf) - i)
                        break
                if hold_close > 0:
                    yield ("text", self.buf[:hold_close])
                    self.buf = self.buf[hold_close:]
                return

            indices.sort()
            first_idx, first_kind = indices[0]

            if first_idx > 0:
                yield ("text", self.buf[:first_idx])
                self.buf = self.buf[first_idx:]

            if first_kind == "think":
                self.buf = self.buf[len(self.THINK_OPEN):]
                self.in_think = True
                continue

            if first_kind == "orphan_close":
                self.buf = self.buf[len(self.THINK_CLOSE):]
                continue

            if first_kind == "orphan_tool_close":
                self.buf = self.buf[len(self.TOOL_CLOSE):]
                continue

            if first_kind == "naked_tool":
                end = _scan_balanced_json(self.buf, 0)
                if end == -1:
                    return  # JSON not complete yet, wait for more chunks
                inner = self.buf[:end]
                try:
                    call = json.loads(inner)
                except json.JSONDecodeError:
                    yield ("text", inner)
                    self.buf = self.buf[end:]
                    continue
                if not (isinstance(call, dict)
                        and "name" in call and "arguments" in call):
                    yield ("text", inner)
                    self.buf = self.buf[end:]
                    continue
                name = call.get("name", "")
                args = call.get("arguments", {})
                if not isinstance(args, str):
                    args = json.dumps(args, ensure_ascii=False)
                self.buf = self.buf[end:]
                tc = {
                    "index": self.index,
                    "id": "call_" + uuid.uuid4().hex[:24],
                    "type": "function",
                    "function": {"name": name, "arguments": args},
                }
                self.index += 1
                self.had_tool_call = True
                yield ("tool_call", tc)
                continue

            # tool_call
            close_idx = self.buf.find(self.TOOL_CLOSE)
            if close_idx == -1:
                return  # wait for more
            inner = self.buf[len(self.TOOL_OPEN):close_idx].strip()
            self.buf = self.buf[close_idx + len(self.TOOL_CLOSE):]

            try:
                call = json.loads(inner)
                name = call.get("name", "")
                args = call.get("arguments", {})
                if not isinstance(args, str):
                    args = json.dumps(args, ensure_ascii=False)
            except json.JSONDecodeError:
                yield ("text", f"<tool_call>{inner}</tool_call>")
                continue

            tc = {
                "index": self.index,
                "id": "call_" + uuid.uuid4().hex[:24],
                "type": "function",
                "function": {"name": name, "arguments": args},
            }
            self.index += 1
            self.had_tool_call = True
            yield ("tool_call", tc)

    def flush(self):
        if not self.buf:
            return
        if self.in_think:
            yield ("reasoning", self.buf)
        else:
            yield ("text", self.buf)
        self.buf = ""


async def translate_stream(
    session: ZaiSession,
    prompt: str,
    model: str,
    has_tools: bool,
):
    completion_id = "chatcmpl-" + uuid.uuid4().hex[:24]
    yield make_openai_chunk(completion_id, model, content="")

    parser = ContentStreamParser(has_tools=has_tools)
    leftover = ""
    final_usage: dict | None = None

    def emit(kind: str, value):
        if kind == "text":
            return make_openai_chunk(completion_id, model, content=value)
        if kind == "reasoning":
            return make_openai_chunk(completion_id, model, reasoning=value)
        return make_openai_chunk(completion_id, model, tool_calls=[value])

    async for raw in session.chat_stream(prompt, model):
        text = leftover + raw
        events = text.split("\n\n")
        leftover = events.pop()

        for ev in events:
            for line in ev.split("\n"):
                if not line.startswith("data: "):
                    continue
                payload = line[6:].strip()
                if not payload or payload == "[DONE]":
                    continue
                try:
                    obj = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                d = obj.get("data", {})
                if not isinstance(d, dict):
                    continue

                if "error" in d:
                    err = d["error"]
                    yield make_openai_chunk(
                        completion_id, model,
                        content=f"\n[z.ai error] {json.dumps(err, ensure_ascii=False)}",
                        finish_reason="stop",
                    )
                    yield "data: [DONE]\n\n"
                    return

                phase = d.get("phase")
                delta = d.get("delta_content")

                if phase == "thinking" and delta:
                    yield make_openai_chunk(completion_id, model, reasoning=delta)
                elif phase == "answer" and delta:
                    for kind, value in parser.feed(delta):
                        yield emit(kind, value)
                elif phase == "other" and "usage" in d:
                    final_usage = d["usage"]

    for kind, value in parser.flush():
        yield emit(kind, value)

    finish = "tool_calls" if parser.had_tool_call else "stop"
    yield make_openai_chunk(
        completion_id, model,
        finish_reason=finish,
        usage=final_usage,
    )
    yield "data: [DONE]\n\n"


# ---------- FastAPI ----------

@asynccontextmanager
async def lifespan(app: FastAPI):
    session = ZaiSession(headless=os.environ.get("ZAI_HEADLESS", "1") != "0")
    await session.start()
    app.state.session = session
    try:
        yield
    finally:
        await session.stop()


app = FastAPI(lifespan=lifespan)


@app.get("/v1/models")
async def models():
    return {
        "object": "list",
        "data": [
            {"id": m, "object": "model", "created": int(time.time()), "owned_by": "z.ai"}
            for m in zai_client.SUPPORTED_MODELS
        ],
    }


@app.post("/v1/chat/completions")
async def chat_completions(req: Request):
    body = await req.json()
    messages = body.get("messages", [])
    model = zai_client.normalize_model(body.get("model"))
    stream = bool(body.get("stream", False))
    tools = body.get("tools") or None

    if not messages:
        return JSONResponse({"error": "messages required"}, status_code=400)

    prompt = messages_to_prompt(messages, tools)
    session: ZaiSession = req.app.state.session
    has_tools = bool(tools)

    if DEBUG:
        print("\n" + "=" * 60)
        print(f"[/v1/chat/completions] stream={stream} has_tools={has_tools} tools_n={len(tools or [])}")
        print(f"[messages] {len(messages)} items, last role={messages[-1].get('role')}")
        print(f"[prompt len] {len(prompt)} chars")
        print(f"[prompt head] {prompt[:500]!r}")
        print(f"[prompt tail] {prompt[-300:]!r}")
        print("=" * 60)

    if stream:
        return StreamingResponse(
            translate_stream(session, prompt, model, has_tools),
            media_type="text/event-stream",
        )

    # Non-streaming: collect chunks
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: list[dict] = []
    usage: dict | None = None
    finish_reason = "stop"

    async for sse in translate_stream(session, prompt, model, has_tools):
        if not sse.startswith("data: "):
            continue
        payload = sse[6:].strip()
        if payload == "[DONE]":
            break
        try:
            obj = json.loads(payload)
        except json.JSONDecodeError:
            continue
        choice = obj["choices"][0]
        delta = choice.get("delta", {})
        if delta.get("content"):
            content_parts.append(delta["content"])
        if delta.get("reasoning_content"):
            reasoning_parts.append(delta["reasoning_content"])
        if delta.get("tool_calls"):
            for tc in delta["tool_calls"]:
                # Aggregate by index — for non-streaming we just collect them
                tool_calls.append(tc)
        if choice.get("finish_reason"):
            finish_reason = choice["finish_reason"]
        if obj.get("usage"):
            usage = obj["usage"]

    msg: dict = {"role": "assistant", "content": "".join(content_parts) or None}
    if reasoning_parts:
        msg["reasoning_content"] = "".join(reasoning_parts)
    if tool_calls:
        msg["tool_calls"] = tool_calls
        if msg["content"] is None:
            msg["content"] = ""

    return {
        "id": "chatcmpl-" + uuid.uuid4().hex[:24],
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": msg, "finish_reason": finish_reason}],
        "usage": usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


# ---------- Anthropic /v1/messages translation ----------

def anthropic_tools_to_simplified(tools: list[dict] | None) -> list[dict]:
    """Convert Anthropic-style tool definitions to the internal simplified shape."""
    if not tools:
        return []
    out = []
    for t in tools:
        out.append({
            "name": t.get("name"),
            "description": t.get("description", ""),
            "parameters": t.get("input_schema", {}),
        })
    return out


def anthropic_messages_to_prompt(
    messages: list[dict],
    system: str | list | None,
    tools_simplified: list[dict],
) -> str:
    """Collapse Anthropic messages + system + tools into a single z.ai prompt."""
    parts: list[str] = []

    if tools_simplified:
        parts.append(
            "[System instructions]\n"
            + TOOL_SYSTEM_TEMPLATE.format(
                tools_json=json.dumps(tools_simplified, indent=2, ensure_ascii=False)
            )
        )

    if system:
        if isinstance(system, list):
            sys_text = "".join(
                blk.get("text", "")
                for blk in system
                if isinstance(blk, dict) and blk.get("type") == "text"
            )
        else:
            sys_text = str(system)
        if sys_text.strip():
            parts.append(f"[System instructions]\n{sys_text}")

    for m in messages:
        role = m.get("role", "user")
        content = m.get("content", "")

        text_chunks: list[str] = []
        tool_uses: list[tuple[str, str]] = []
        tool_results: list[tuple[str, str]] = []

        if isinstance(content, str):
            text_chunks.append(content)
        else:
            for blk in content or []:
                if not isinstance(blk, dict):
                    continue
                btype = blk.get("type")
                if btype == "text":
                    text_chunks.append(blk.get("text", ""))
                elif btype == "tool_use":
                    args = blk.get("input", {})
                    if not isinstance(args, str):
                        args = json.dumps(args, ensure_ascii=False)
                    tool_uses.append((blk.get("name", ""), args))
                elif btype == "tool_result":
                    tr_content = blk.get("content", "")
                    if isinstance(tr_content, list):
                        tr_content = "".join(
                            c.get("text", "")
                            for c in tr_content
                            if isinstance(c, dict) and c.get("type") == "text"
                        )
                    tool_results.append((blk.get("tool_use_id", ""), str(tr_content)))
                # silently drop image and other unsupported blocks

        text = "".join(text_chunks)

        if role == "user":
            for tu_id, tr in tool_results:
                parts.append(f"[Tool result: {tu_id}]\n{tr}")
            if text:
                parts.append(f"[User]\n{text}")
        elif role == "assistant":
            chunks = []
            if text:
                chunks.append(text)
            for name, args in tool_uses:
                chunks.append(
                    f'<tool_call>\n{{"name": "{name}", "arguments": {args}}}\n</tool_call>'
                )
            if chunks:
                parts.append("[Assistant]\n" + "\n".join(chunks))

    return "\n\n".join(parts)


def make_anthropic_event(event_name: str, data: dict) -> str:
    return f"event: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def translate_stream_anthropic(
    session: ZaiSession,
    prompt: str,
    model: str,
    has_tools: bool,
    thinking_enabled: bool,
):
    msg_id = "msg_" + uuid.uuid4().hex[:24]

    yield make_anthropic_event("message_start", {
        "type": "message_start",
        "message": {
            "id": msg_id,
            "type": "message",
            "role": "assistant",
            "content": [],
            "model": model,
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0},
        },
    })
    yield "event: ping\ndata: {\"type\":\"ping\"}\n\n"

    parser = ContentStreamParser(has_tools=has_tools)
    leftover = ""
    final_usage: dict | None = None

    block_idx = -1
    cur_kind: str | None = None
    stop_reason = "end_turn"

    def open_block(kind: str, block: dict) -> str:
        nonlocal block_idx, cur_kind
        block_idx += 1
        cur_kind = kind
        return make_anthropic_event("content_block_start", {
            "type": "content_block_start",
            "index": block_idx,
            "content_block": block,
        })

    def close_block() -> str:
        nonlocal cur_kind
        ev = make_anthropic_event("content_block_stop", {
            "type": "content_block_stop",
            "index": block_idx,
        })
        cur_kind = None
        return ev

    def handle_event(kind: str, value) -> list[str]:
        nonlocal stop_reason
        out: list[str] = []
        if kind == "text":
            if cur_kind != "text":
                if cur_kind:
                    out.append(close_block())
                out.append(open_block("text", {"type": "text", "text": ""}))
            out.append(make_anthropic_event("content_block_delta", {
                "type": "content_block_delta",
                "index": block_idx,
                "delta": {"type": "text_delta", "text": value},
            }))
        elif kind == "reasoning":
            if not thinking_enabled:
                return out
            if cur_kind != "thinking":
                if cur_kind:
                    out.append(close_block())
                out.append(open_block("thinking", {"type": "thinking", "thinking": ""}))
            out.append(make_anthropic_event("content_block_delta", {
                "type": "content_block_delta",
                "index": block_idx,
                "delta": {"type": "thinking_delta", "thinking": value},
            }))
        elif kind == "tool_call":
            if cur_kind:
                out.append(close_block())
            tool_id = "toolu_" + uuid.uuid4().hex[:24]
            out.append(open_block("tool_use", {
                "type": "tool_use",
                "id": tool_id,
                "name": value["function"]["name"],
                "input": {},
            }))
            out.append(make_anthropic_event("content_block_delta", {
                "type": "content_block_delta",
                "index": block_idx,
                "delta": {
                    "type": "input_json_delta",
                    "partial_json": value["function"]["arguments"],
                },
            }))
            out.append(close_block())
            stop_reason = "tool_use"
        return out

    async for raw in session.chat_stream(prompt, model):
        text = leftover + raw
        events = text.split("\n\n")
        leftover = events.pop()

        for ev in events:
            for line in ev.split("\n"):
                if not line.startswith("data: "):
                    continue
                payload = line[6:].strip()
                if not payload or payload == "[DONE]":
                    continue
                try:
                    obj = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                d = obj.get("data", {})
                if not isinstance(d, dict):
                    continue

                if "error" in d:
                    err = d["error"]
                    err_text = f"\n[z.ai error] {json.dumps(err, ensure_ascii=False)}"
                    if cur_kind != "text":
                        if cur_kind:
                            yield close_block()
                        yield open_block("text", {"type": "text", "text": ""})
                    yield make_anthropic_event("content_block_delta", {
                        "type": "content_block_delta",
                        "index": block_idx,
                        "delta": {"type": "text_delta", "text": err_text},
                    })
                    if cur_kind:
                        yield close_block()
                    yield make_anthropic_event("message_delta", {
                        "type": "message_delta",
                        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                        "usage": {"output_tokens": 0},
                    })
                    yield make_anthropic_event("message_stop", {"type": "message_stop"})
                    return

                phase = d.get("phase")
                delta_text = d.get("delta_content")

                if phase == "thinking" and delta_text:
                    for piece in handle_event("reasoning", delta_text):
                        yield piece
                elif phase == "answer" and delta_text:
                    for kind, value in parser.feed(delta_text):
                        for piece in handle_event(kind, value):
                            yield piece
                elif phase == "other" and "usage" in d:
                    final_usage = d["usage"]

    for kind, value in parser.flush():
        for piece in handle_event(kind, value):
            yield piece

    if cur_kind:
        yield close_block()

    if parser.had_tool_call:
        stop_reason = "tool_use"

    out_tokens = (final_usage or {}).get("completion_tokens", 0)

    yield make_anthropic_event("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": stop_reason, "stop_sequence": None},
        "usage": {"output_tokens": out_tokens},
    })
    yield make_anthropic_event("message_stop", {"type": "message_stop"})


@app.post("/v1/messages")
async def messages_endpoint(req: Request):
    body = await req.json()
    messages = body.get("messages", [])
    model = zai_client.normalize_model(body.get("model"))
    stream = bool(body.get("stream", False))
    system = body.get("system")
    raw_tools = body.get("tools") or []
    thinking_enabled = (body.get("thinking") or {}).get("type") == "enabled"

    if not messages:
        return JSONResponse(
            {"type": "error", "error": {"type": "invalid_request_error", "message": "messages required"}},
            status_code=400,
        )

    tools_simplified = anthropic_tools_to_simplified(raw_tools)
    has_tools = bool(tools_simplified)
    prompt = anthropic_messages_to_prompt(messages, system, tools_simplified)
    session: ZaiSession = req.app.state.session

    if stream:
        return StreamingResponse(
            translate_stream_anthropic(session, prompt, model, has_tools, thinking_enabled),
            media_type="text/event-stream",
        )

    # Non-streaming: aggregate streamed events into a single Anthropic-format message
    blocks: list[dict] = []
    cur_text: list[str] = []
    cur_thinking: list[str] = []
    stop_reason = "end_turn"
    out_tokens = 0

    def flush_text():
        if cur_text:
            blocks.append({"type": "text", "text": "".join(cur_text)})
            cur_text.clear()

    def flush_thinking():
        if cur_thinking:
            blocks.append({"type": "thinking", "thinking": "".join(cur_thinking)})
            cur_thinking.clear()

    async for sse in translate_stream_anthropic(
        session, prompt, model, has_tools, thinking_enabled
    ):
        if not sse.startswith("event: "):
            continue
        try:
            _, data_line = sse.strip().split("\n", 1)
        except ValueError:
            continue
        if not data_line.startswith("data: "):
            continue
        try:
            obj = json.loads(data_line[6:])
        except json.JSONDecodeError:
            continue

        t = obj.get("type")
        if t == "content_block_start":
            cb = obj.get("content_block", {})
            if cb.get("type") == "tool_use":
                flush_text(); flush_thinking()
                blocks.append({
                    "type": "tool_use",
                    "id": cb.get("id"),
                    "name": cb.get("name"),
                    "input": {},
                })
        elif t == "content_block_delta":
            d = obj.get("delta", {})
            dt = d.get("type")
            if dt == "text_delta":
                cur_text.append(d.get("text", ""))
            elif dt == "thinking_delta":
                cur_thinking.append(d.get("thinking", ""))
            elif dt == "input_json_delta":
                if blocks and blocks[-1].get("type") == "tool_use":
                    raw_args = d.get("partial_json", "")
                    try:
                        blocks[-1]["input"] = json.loads(raw_args) if raw_args else {}
                    except json.JSONDecodeError:
                        blocks[-1]["input"] = {"_raw": raw_args}
        elif t == "message_delta":
            stop_reason = obj.get("delta", {}).get("stop_reason", stop_reason)
            out_tokens = obj.get("usage", {}).get("output_tokens", out_tokens)

    flush_text(); flush_thinking()

    return {
        "id": "msg_" + uuid.uuid4().hex[:24],
        "type": "message",
        "role": "assistant",
        "content": blocks,
        "model": model,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 0, "output_tokens": out_tokens},
    }



# ---------- OpenAI Responses API (for Codex CLI) ----------
#
# Codex CLI 0.50+ requires `wire_api = "responses"`. The Responses API differs
# from chat completions in:
#   - Endpoint:  /v1/responses
#   - Request:   `input` (string or list of items) + `instructions` instead of `messages`
#   - Tools:     {type:"function", name, parameters} (no nested `function`)
#   - Stream:    Named events (response.created, response.output_text.delta, ...)
#                with discrete output_items: reasoning, message, function_call.

def responses_input_to_messages(input_data, instructions: str | None) -> list[dict]:
    """Convert Responses-API `input` + `instructions` into chat-style messages."""
    messages: list[dict] = []
    if instructions:
        messages.append({"role": "system", "content": instructions})

    if isinstance(input_data, str):
        messages.append({"role": "user", "content": input_data})
        return messages

    if not isinstance(input_data, list):
        return messages

    for item in input_data:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type", "message")

        if item_type == "message":
            role = item.get("role", "user")
            content = item.get("content", "")
            if isinstance(content, list):
                text_parts = []
                for c in content:
                    if isinstance(c, dict) and c.get("type") in (
                        "input_text", "output_text", "text", "input_image"
                    ):
                        text_parts.append(c.get("text", ""))
                content = "".join(text_parts)
            messages.append({"role": role, "content": content})

        elif item_type == "function_call":
            call_id = item.get("call_id") or item.get("id", "")
            messages.append({
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": item.get("name", ""),
                        "arguments": item.get("arguments", "{}"),
                    },
                }],
            })

        elif item_type == "function_call_output":
            messages.append({
                "role": "tool",
                "tool_call_id": item.get("call_id", ""),
                "content": item.get("output", ""),
            })

        elif item_type == "reasoning":
            # Drop prior reasoning summaries — model regenerates per turn
            continue

    return messages


def responses_tools_to_chat_tools(tools):
    """Responses-API tools (flat) -> chat-completions tools (nested function)."""
    if not tools:
        return None
    out = []
    for t in tools:
        if t.get("type") != "function":
            continue
        out.append({
            "type": "function",
            "function": {
                "name": t.get("name", ""),
                "description": t.get("description", ""),
                "parameters": t.get("parameters", {}),
            },
        })
    return out


def make_responses_event(event_name: str, data: dict) -> str:
    return f"event: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


class ResponsesStreamBuilder:
    """Stateful builder for OpenAI Responses-API SSE event sequences.

    Tracks open output items (reasoning / message / function_call), increments
    output_index correctly, and emits the right open/close pairs even when
    z.ai SSE chunks arrive interleaved.
    """

    def __init__(self, model: str):
        self.response_id = "resp_" + uuid.uuid4().hex[:24]
        self.created = int(time.time())
        self.model = model
        self.output_index = 0
        self.seq = 0

        self.reasoning_started = False
        self.reasoning_item_id: str | None = None
        self.reasoning_acc: list[str] = []

        self.text_started = False
        self.text_item_id: str | None = None
        self.text_acc: list[str] = []

        self.usage: dict | None = None
        self.had_tool_call = False
        self.completed_items: list[dict] = []

    def _next_seq(self) -> int:
        n = self.seq
        self.seq += 1
        return n

    def _ev(self, event_name: str, data: dict) -> str:
        data["sequence_number"] = self._next_seq()
        return make_responses_event(event_name, data)

    def _initial_response(self) -> dict:
        return {
            "id": self.response_id,
            "object": "response",
            "created_at": self.created,
            "model": self.model,
            "status": "in_progress",
            "output": [],
        }

    def created_event(self) -> str:
        return self._ev("response.created", {
            "type": "response.created",
            "response": self._initial_response(),
        })

    def in_progress_event(self) -> str:
        return self._ev("response.in_progress", {
            "type": "response.in_progress",
            "response": self._initial_response(),
        })

    def open_reasoning(self):
        if self.reasoning_started or self.text_started:
            return
        self.reasoning_started = True
        self.reasoning_item_id = "rs_" + uuid.uuid4().hex[:20]
        yield self._ev("response.output_item.added", {
            "type": "response.output_item.added",
            "output_index": self.output_index,
            "item": {
                "id": self.reasoning_item_id,
                "type": "reasoning",
                "summary": [],
            },
        })
        yield self._ev("response.reasoning_summary_part.added", {
            "type": "response.reasoning_summary_part.added",
            "item_id": self.reasoning_item_id,
            "output_index": self.output_index,
            "summary_index": 0,
            "part": {"type": "summary_text", "text": ""},
        })

    def reasoning_delta(self, text: str):
        for ev in self.open_reasoning():
            yield ev
        self.reasoning_acc.append(text)
        yield self._ev("response.reasoning_summary_text.delta", {
            "type": "response.reasoning_summary_text.delta",
            "item_id": self.reasoning_item_id,
            "output_index": self.output_index,
            "summary_index": 0,
            "delta": text,
        })

    def close_reasoning(self):
        if not self.reasoning_started:
            return
        full = "".join(self.reasoning_acc)
        yield self._ev("response.reasoning_summary_text.done", {
            "type": "response.reasoning_summary_text.done",
            "item_id": self.reasoning_item_id,
            "output_index": self.output_index,
            "summary_index": 0,
            "text": full,
        })
        yield self._ev("response.reasoning_summary_part.done", {
            "type": "response.reasoning_summary_part.done",
            "item_id": self.reasoning_item_id,
            "output_index": self.output_index,
            "summary_index": 0,
            "part": {"type": "summary_text", "text": full},
        })
        item = {
            "id": self.reasoning_item_id,
            "type": "reasoning",
            "summary": [{"type": "summary_text", "text": full}],
        }
        self.completed_items.append(item)
        yield self._ev("response.output_item.done", {
            "type": "response.output_item.done",
            "output_index": self.output_index,
            "item": item,
        })
        self.reasoning_started = False
        self.reasoning_acc = []
        self.output_index += 1

    def open_text(self):
        if self.text_started:
            return
        for ev in self.close_reasoning():
            yield ev
        self.text_started = True
        self.text_item_id = "msg_" + uuid.uuid4().hex[:20]
        yield self._ev("response.output_item.added", {
            "type": "response.output_item.added",
            "output_index": self.output_index,
            "item": {
                "id": self.text_item_id,
                "type": "message",
                "role": "assistant",
                "status": "in_progress",
                "content": [],
            },
        })
        yield self._ev("response.content_part.added", {
            "type": "response.content_part.added",
            "item_id": self.text_item_id,
            "output_index": self.output_index,
            "content_index": 0,
            "part": {"type": "output_text", "text": "", "annotations": []},
        })

    def text_delta(self, text: str):
        for ev in self.open_text():
            yield ev
        self.text_acc.append(text)
        yield self._ev("response.output_text.delta", {
            "type": "response.output_text.delta",
            "item_id": self.text_item_id,
            "output_index": self.output_index,
            "content_index": 0,
            "delta": text,
        })

    def close_text(self):
        if not self.text_started:
            return
        full = "".join(self.text_acc)
        yield self._ev("response.output_text.done", {
            "type": "response.output_text.done",
            "item_id": self.text_item_id,
            "output_index": self.output_index,
            "content_index": 0,
            "text": full,
        })
        yield self._ev("response.content_part.done", {
            "type": "response.content_part.done",
            "item_id": self.text_item_id,
            "output_index": self.output_index,
            "content_index": 0,
            "part": {"type": "output_text", "text": full, "annotations": []},
        })
        item = {
            "id": self.text_item_id,
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": full, "annotations": []}],
        }
        self.completed_items.append(item)
        yield self._ev("response.output_item.done", {
            "type": "response.output_item.done",
            "output_index": self.output_index,
            "item": item,
        })
        self.text_started = False
        self.text_acc = []
        self.output_index += 1

    def emit_tool_call(self, tc: dict):
        for ev in self.close_reasoning():
            yield ev
        for ev in self.close_text():
            yield ev

        self.had_tool_call = True
        item_id = "fc_" + uuid.uuid4().hex[:20]
        call_id = tc.get("id") or "call_" + uuid.uuid4().hex[:20]
        name = tc["function"]["name"]
        args = tc["function"].get("arguments", "{}")
        if not isinstance(args, str):
            args = json.dumps(args, ensure_ascii=False)

        yield self._ev("response.output_item.added", {
            "type": "response.output_item.added",
            "output_index": self.output_index,
            "item": {
                "id": item_id,
                "type": "function_call",
                "call_id": call_id,
                "name": name,
                "arguments": "",
                "status": "in_progress",
            },
        })
        yield self._ev("response.function_call_arguments.delta", {
            "type": "response.function_call_arguments.delta",
            "item_id": item_id,
            "output_index": self.output_index,
            "delta": args,
        })
        yield self._ev("response.function_call_arguments.done", {
            "type": "response.function_call_arguments.done",
            "item_id": item_id,
            "output_index": self.output_index,
            "arguments": args,
        })
        item = {
            "id": item_id,
            "type": "function_call",
            "call_id": call_id,
            "name": name,
            "arguments": args,
            "status": "completed",
        }
        self.completed_items.append(item)
        yield self._ev("response.output_item.done", {
            "type": "response.output_item.done",
            "output_index": self.output_index,
            "item": item,
        })
        self.output_index += 1

    def completed_events(self):
        for ev in self.close_reasoning():
            yield ev
        for ev in self.close_text():
            yield ev
        final_response = {
            "id": self.response_id,
            "object": "response",
            "created_at": self.created,
            "model": self.model,
            "status": "completed",
            "output": list(self.completed_items),
            "usage": self.usage or {
                "input_tokens": 0, "output_tokens": 0, "total_tokens": 0,
            },
        }
        yield self._ev("response.completed", {
            "type": "response.completed",
            "response": final_response,
        })


async def responses_stream(
    session: ZaiSession, prompt: str, model: str, has_tools: bool,
):
    builder = ResponsesStreamBuilder(model)

    tap_path = os.environ.get("ZAI_RESPONSES_TAP")
    tap = open(tap_path, "a") if tap_path else None

    def out(ev: str) -> str:
        if tap:
            tap.write(ev)
            tap.flush()
        return ev

    try:
        yield out(builder.created_event())
        yield out(builder.in_progress_event())

        parser = ContentStreamParser(has_tools=has_tools)
        leftover = ""

        async for raw in session.chat_stream(prompt, model):
            text = leftover + raw
            events = text.split("\n\n")
            leftover = events.pop()

            for ev in events:
                for line in ev.split("\n"):
                    if not line.startswith("data: "):
                        continue
                    payload = line[6:].strip()
                    if not payload or payload == "[DONE]":
                        continue
                    try:
                        obj = json.loads(payload)
                    except json.JSONDecodeError:
                        continue
                    d = obj.get("data", {})
                    if not isinstance(d, dict):
                        continue

                    if "error" in d:
                        err = d["error"]
                        for e in builder.text_delta(
                            f"\n[z.ai error] {json.dumps(err, ensure_ascii=False)}"
                        ):
                            yield out(e)
                        for e in builder.completed_events():
                            yield out(e)
                        return

                    phase = d.get("phase")
                    delta = d.get("delta_content")

                    if phase == "thinking" and delta:
                        for e in builder.reasoning_delta(delta):
                            yield out(e)
                    elif phase == "answer" and delta:
                        for kind, value in parser.feed(delta):
                            if kind == "text":
                                for e in builder.text_delta(value):
                                    yield out(e)
                            elif kind == "reasoning":
                                for e in builder.reasoning_delta(value):
                                    yield out(e)
                            elif kind == "tool_call":
                                for e in builder.emit_tool_call(value):
                                    yield out(e)
                    elif phase == "other" and "usage" in d:
                        u = d["usage"]
                        builder.usage = {
                            "input_tokens": u.get("prompt_tokens", 0),
                            "output_tokens": u.get("completion_tokens", 0),
                            "total_tokens": u.get("total_tokens", 0),
                        }

        for kind, value in parser.flush():
            if kind == "text":
                for e in builder.text_delta(value):
                    yield out(e)
            elif kind == "reasoning":
                for e in builder.reasoning_delta(value):
                    yield out(e)
            elif kind == "tool_call":
                for e in builder.emit_tool_call(value):
                    yield out(e)

        for e in builder.completed_events():
            yield out(e)
    finally:
        if tap:
            tap.close()


@app.post("/v1/responses")
async def responses_endpoint(req: Request):
    body = await req.json()
    debug("POST /v1/responses", {
        "model": body.get("model"),
        "stream": body.get("stream"),
        "input_type": type(body.get("input")).__name__,
        "input_len": (
            len(body["input"]) if isinstance(body.get("input"), (list, str)) else None
        ),
        "instructions_len": len(body.get("instructions") or ""),
        "tools": len(body.get("tools") or []),
    })

    model = zai_client.normalize_model(body.get("model"))
    instructions = body.get("instructions")
    input_data = body.get("input", "")
    # OpenAI Responses API defaults stream to false; only stream when asked.
    stream = bool(body.get("stream", False))
    tools_responses = body.get("tools") or []

    messages = responses_input_to_messages(input_data, instructions)
    chat_tools = responses_tools_to_chat_tools(tools_responses)

    if not messages:
        return JSONResponse({"error": "input required"}, status_code=400)

    prompt = messages_to_prompt(messages, chat_tools)
    session: ZaiSession = req.app.state.session
    has_tools = bool(chat_tools)

    if stream:
        return StreamingResponse(
            responses_stream(session, prompt, model, has_tools),
            media_type="text/event-stream",
        )

    # Non-streaming: drain the stream and collect output text + tool calls
    text_parts: list[str] = []
    tool_calls: list[dict] = []
    parser = ContentStreamParser(has_tools=has_tools)

    async for raw in session.chat_stream(prompt, model):
        for ev in (raw).split("\n\n"):
            for line in ev.split("\n"):
                if not line.startswith("data: "):
                    continue
                payload = line[6:].strip()
                if not payload or payload == "[DONE]":
                    continue
                try:
                    obj = json.loads(payload)
                except json.JSONDecodeError:
                    continue
                d = obj.get("data", {})
                if not isinstance(d, dict):
                    continue
                phase = d.get("phase")
                delta = d.get("delta_content")
                if phase == "answer" and delta:
                    for kind, value in parser.feed(delta):
                        if kind == "text":
                            text_parts.append(value)
                        elif kind == "tool_call":
                            tool_calls.append(value)

    # The parser holds back a tail that could be a partial tag; without this
    # flush the last few characters of the answer are silently dropped.
    for kind, value in parser.flush():
        if kind == "text":
            text_parts.append(value)
        elif kind == "tool_call":
            tool_calls.append(value)

    output = []
    if text_parts:
        output.append({
            "id": "msg_" + uuid.uuid4().hex[:20],
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{
                "type": "output_text",
                "text": "".join(text_parts),
                "annotations": [],
            }],
        })
    for tc in tool_calls:
        output.append({
            "id": "fc_" + uuid.uuid4().hex[:20],
            "type": "function_call",
            "call_id": tc.get("id", ""),
            "name": tc["function"]["name"],
            "arguments": tc["function"]["arguments"],
            "status": "completed",
        })

    return {
        "id": "resp_" + uuid.uuid4().hex[:24],
        "object": "response",
        "created_at": int(time.time()),
        "model": model,
        "status": "completed",
        "output": output,
        "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
    }


if __name__ == "__main__":
    uvicorn.run("zai_server:app", host="0.0.0.0", port=8088, log_level="info")
