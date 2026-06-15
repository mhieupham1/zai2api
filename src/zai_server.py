#!/usr/bin/env python3
"""
OpenAI-compatible server backed by chat.z.ai (GLM-5.1) via Playwright.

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
    model:     glm-5.1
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

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
)


def debug(label: str, payload):
    if not DEBUG:
        return
    if isinstance(payload, (dict, list)):
        s = json.dumps(payload, ensure_ascii=False)[:2000]
    else:
        s = str(payload)[:2000]
    print(f"[debug] {label}: {s}", flush=True)

HOOK_SCRIPT = r"""
(() => {
  if (window.__zaiHookInstalled) return;
  window.__zaiHookInstalled = true;
  console.log('[zai-hook] installing fetch hook');

  const origFetch = window.fetch;
  window.fetch = async function (input, init) {
    const url = typeof input === 'string' ? input : (input && input.url) || '';
    if (url.includes('/api/v2/chat/completions')) {
      console.log('[zai-hook] intercepting', url.substring(0, 80));
    }
    const resp = await origFetch.apply(this, arguments);

    if (url.includes('/api/v2/chat/completions')) {
      console.log('[zai-hook] resp status', resp.status, 'has body', !!resp.body);
      if (!resp.body) {
        try { window.__zaiPushChunk('__DONE__'); } catch (e) {}
        return resp;
      }
      const [a, b] = resp.body.tee();
      (async () => {
        const reader = a.getReader();
        const decoder = new TextDecoder();
        let total = 0;
        try {
          while (true) {
            const { done, value } = await reader.read();
            if (done) {
              console.log('[zai-hook] stream done, total bytes', total);
              window.__zaiPushChunk('__DONE__');
              break;
            }
            total += value.byteLength;
            window.__zaiPushChunk(decoder.decode(value, { stream: true }));
          }
        } catch (e) {
          console.log('[zai-hook] stream error', e && e.message);
          try { window.__zaiPushChunk('__DONE__'); } catch (_) {}
        }
      })();
      return new Response(b, {
        status: resp.status,
        statusText: resp.statusText,
        headers: resp.headers,
      });
    }
    return resp;
  };
})();
"""


class ZaiSession:
    """Capture-and-replay strategy.

    Mỗi request /v1/* tạo 1 BrowserContext mới, type placeholder để frontend
    giải captcha → intercept /completions → đọc captcha_verify_param → đóng
    context → tự POST /completions qua httpx với prompt thật + signature mới.

    Lý do dùng fresh context mỗi request: persistent context bị Aliyun
    Captcha SDK đánh dấu sau vài lần solve liên tiếp → captcha bị reject.
    """

    def __init__(self, headless: bool = True):
        self.headless = headless
        self.playwright = None
        self.browser = None
        self.lock = asyncio.Lock()

    async def start(self):
        self.playwright = await async_playwright().start()
        self.browser = await self.playwright.chromium.launch(headless=self.headless)
        print("[zai] browser ready", flush=True)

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

    async def _capture_captcha(self) -> dict:
        """Open fresh context, type "_", intercept /completions, return captcha + metadata.

        Retry 1 lần nếu page load không thấy #chat-input (network glitch hoặc
        z.ai phục vụ trang trắng tạm thời). Trên fail cuối, screenshot ra
        /tmp/zai_capture_fail.png để debug.
        """
        from urllib.parse import urlparse, parse_qs

        last_err: Exception | None = None
        for attempt in range(2):
            context = await self.browser.new_context(user_agent=USER_AGENT)
            await context.add_cookies([{
                "name": "token", "value": zai_client.BEARER,
                "domain": "chat.z.ai", "path": "/",
                "httpOnly": False, "secure": True, "sameSite": "Lax",
            }])
            page = await context.new_page()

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
                    try:
                        await route.continue_()
                    except Exception:
                        pass
                    return
                if not body.get("captcha_verify_param"):
                    try:
                        await route.continue_()
                    except Exception:
                        pass
                    return
                qs = parse_qs(urlparse(req.url).query)
                captured["captcha"] = body["captcha_verify_param"]
                captured["chat_id"] = body.get("chat_id")
                captured["timestamp"] = qs.get("timestamp", [""])[0]
                captured["requestId"] = qs.get("requestId", [""])[0]
                captured["user_id"] = qs.get("user_id", [""])[0]
                captured["query"] = {k: v[0] for k, v in qs.items()}
                captured["body"] = body
                captured_event.set()
                try:
                    await route.abort()
                except Exception:
                    pass

            try:
                await page.route("**/api/v2/chat/completions*", on_route)
                await page.goto("https://chat.z.ai/", wait_until="domcontentloaded", timeout=30000)
                await page.wait_for_selector("#chat-input", timeout=30000)
                await page.click("#chat-input")
                await page.fill("#chat-input", "_")
                await page.press("#chat-input", "Enter")
                await asyncio.wait_for(captured_event.wait(), timeout=30)
                return captured
            except Exception as e:
                last_err = e
                print(
                    f"[zai] capture attempt {attempt+1}/2 failed: {type(e).__name__}: {e}",
                    flush=True,
                )
                if attempt == 1:
                    try:
                        await page.screenshot(path="/tmp/zai_capture_fail.png", full_page=True)
                        print("[zai] screenshot saved: /tmp/zai_capture_fail.png", flush=True)
                    except Exception:
                        pass
                    try:
                        url = page.url
                        title = await page.title()
                        print(f"[zai] failed page url={url!r} title={title!r}", flush=True)
                    except Exception:
                        pass
            finally:
                try:
                    await context.close()
                except Exception:
                    pass

        raise RuntimeError(f"capture_captcha failed after retries: {last_err}")

    async def chat_stream(self, prompt: str):
        """Stream z.ai SSE chunks for `prompt` via capture-and-replay."""
        async with self.lock:
            print(f"[zai] real prompt ({len(prompt)} chars): {prompt[:120]!r}", flush=True)

            captured = await self._capture_captcha()
            print(
                f"[zai] captcha captured ts={captured['timestamp']} "
                f"req={captured['requestId'][:8]} chat={captured['chat_id']}",
                flush=True,
            )

            body = json.loads(json.dumps(captured["body"]))
            msgs = body.get("messages") or []
            if msgs and isinstance(msgs[-1], dict):
                msgs[-1]["content"] = prompt
            # Prefill: when tools are active, open a <tool_call> block on the
            # assistant turn so GLM is forced to continue with the JSON instead
            # of a chatty preamble ("Để tôi xem..."). The opening tag lives in
            # the prefill, so the model's output starts at the JSON body —
            # the parser's naked-JSON path picks it up; the trailing
            # </tool_call> is swallowed as an orphan close.
            if "<tool_call>" in prompt:
                msgs.append({"role": "assistant", "content": "<tool_call>\n"})
            body["signature_prompt"] = prompt
            body["id"] = str(uuid.uuid4())
            body["current_user_message_id"] = str(uuid.uuid4())
            body["current_user_message_parent_id"] = str(uuid.uuid4())

            ts = int(captured["timestamp"])
            req_id = captured["requestId"]
            user_id = captured["user_id"]
            sig = zai_client.compute_signature(req_id, ts, user_id, prompt)

            query = dict(captured["query"])
            headers = {
                "accept": "*/*",
                "accept-language": "en-US",
                "authorization": f"Bearer {zai_client.BEARER}",
                "content-type": "application/json",
                "origin": "https://chat.z.ai",
                "referer": f"https://chat.z.ai/c/{captured.get('chat_id', '')}",
                "user-agent": USER_AGENT,
                "x-fe-version": "prod-fe-1.1.46",
                "x-region": "overseas",
                "x-signature": sig,
            }

            print(f"[zai] replay POST sig={sig[:16]}…", flush=True)
            raw_tap_path = os.environ.get("ZAI_RAW_TAP")
            raw_tap = open(raw_tap_path, "a") if raw_tap_path else None
            if raw_tap:
                raw_tap.write(f"\n===== prompt={prompt[:200]!r} =====\n")
                raw_tap.flush()
            async with httpx.AsyncClient(timeout=180) as client:
                async with client.stream(
                    "POST",
                    "https://chat.z.ai/api/v2/chat/completions",
                    params=query,
                    headers=headers,
                    json=body,
                ) as resp:
                    print(f"[zai] replay HTTP {resp.status_code}", flush=True)
                    if resp.status_code != 200:
                        text = (await resp.aread()).decode("utf-8", errors="replace")
                        print(f"[zai] replay err: {text[:500]}", flush=True)
                        if raw_tap:
                            raw_tap.close()
                        return
                    chunk_count = 0
                    answer_buf: list[str] = []
                    async for line in resp.aiter_lines():
                        if not line:
                            continue
                        chunk_count += 1
                        if chunk_count <= 3:
                            print(f"[zai] chunk #{chunk_count}: {line[:200]!r}", flush=True)
                        if raw_tap and line.startswith("data: "):
                            try:
                                obj = json.loads(line[6:])
                                d = obj.get("data") or {}
                                if isinstance(d, dict) and d.get("phase") == "answer":
                                    delta = d.get("delta_content") or ""
                                    if delta:
                                        answer_buf.append(delta)
                                        raw_tap.write(delta)
                                        raw_tap.flush()
                            except Exception:
                                pass
                        yield line + "\n\n"
                    print(f"[zai] stream done ({chunk_count} lines)", flush=True)
                    if raw_tap:
                        full_answer = "".join(answer_buf)
                        has_tool = "<tool_call>" in full_answer
                        raw_tap.write(
                            f"\n----- end (answer_len={len(full_answer)} "
                            f"has_tool_call={has_tool}) -----\n"
                        )
                        raw_tap.close()
                        print(
                            f"[zai] answer_len={len(full_answer)} "
                            f"has_tool_call={has_tool}",
                            flush=True,
                        )


# ---------- Tool calling: prompt template + parser ----------

TOOL_SYSTEM_TEMPLATE = """You have access to the following tools. Use them when they help answer the user's request.

{tools_json}

# Tool call format (CRITICAL — follow exactly)

When you decide to call a tool, your ENTIRE response must be a single XML block in this exact form:

<tool_call>
{{"name": "<tool_name>", "arguments": {{<json arguments>}}}}
</tool_call>

# Examples

User asks: "What's the weather in Tokyo?"
Correct response (and ONLY this — no other text):
<tool_call>
{{"name": "get_weather", "arguments": {{"city": "Tokyo"}}}}
</tool_call>

User asks: "Add 3 and 5"
Correct response:
<tool_call>
{{"name": "add", "arguments": {{"a": 3, "b": 5}}}}
</tool_call>

# Rules
- Open with literally `<tool_call>` and close with literally `</tool_call>`. Do not use parentheses, code fences, or any other wrapper.
- Do NOT write `({{"name": ...}})`, `\\\\boxed{{...}}`, or any other format.
- `arguments` MUST be valid JSON matching the tool's parameter schema.
- To call multiple tools in one turn, emit multiple <tool_call> blocks back-to-back with no text between them.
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

# GLM-5.1 sometimes emits a raw {"name": ..., "arguments": ...} object instead of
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
            # Naked JSON fallback: GLM-5.1 sometimes emits {"name":..,"arguments":..}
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

    async for raw in session.chat_stream(prompt):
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
    session = ZaiSession(headless=True)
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
            {"id": "glm-5.1", "object": "model", "created": int(time.time()), "owned_by": "z.ai"},
        ],
    }


@app.post("/v1/chat/completions")
async def chat_completions(req: Request):
    body = await req.json()
    messages = body.get("messages", [])
    model = body.get("model", "glm-5.1")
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

    async for raw in session.chat_stream(prompt):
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
    model = body.get("model", "glm-5.1")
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

        async for raw in session.chat_stream(prompt):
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

    model = body.get("model", "glm-5.1")
    instructions = body.get("instructions")
    input_data = body.get("input", "")
    stream = bool(body.get("stream", True))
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

    async for raw in session.chat_stream(prompt):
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
