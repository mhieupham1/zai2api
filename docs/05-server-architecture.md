# Server Architecture

`src/zai_server.py` — single-file FastAPI server bridge giữa OpenAI/Anthropic API và chat.z.ai web UI.

## Sơ đồ

Strategy hiện tại là **capture-and-replay**: dùng browser chỉ để lấy `captcha_verify_param` (thứ duy nhất không sinh được bằng Python), rồi tự replay request bằng httpx với prompt thật + signature tự tính.

```
┌─────────────┐
│ Cline /     │  OpenAI or Anthropic format
│ Cursor /    │ ───────────────────────────┐
│ Claude Code │                            │
└─────────────┘                            ▼
                                   ┌──────────────────┐
                                   │  FastAPI server  │
                                   │  localhost:8088  │
                                   │                  │
                                   │  /v1/chat/...    │ (OpenAI)
                                   │  /v1/messages    │ (Anthropic)
                                   │  /v1/responses   │ (OpenAI Responses)
                                   └────────┬─────────┘
                                            │
                                            │ messages_to_prompt()
                                            ▼
                                   ┌──────────────────┐
                                   │  ZaiSession      │
                                   │  (singleton)     │
                                   │  asyncio.Lock    │
                                   └────────┬─────────┘
                                            │
                       ┌────────────────────┴────────────────────┐
                       │ STEP 1: _capture_captcha()               │
                       │ - fresh context + token cookie           │
                       │ - goto chat.z.ai, fill "#chat-input"="_" │
                       │ - route handler bắt /completions:        │
                       │     lấy captcha + query metadata          │
                       │     rồi route.abort() (KHÔNG gửi đi)     │
                       └────────────────────┬────────────────────┘
                                            │ captcha, requestId,
                                            │ timestamp, user_id
                                            ▼
                       ┌─────────────────────────────────────────┐
                       │ STEP 2: replay bằng httpx                │
                       │ - body.messages[-1].content = prompt thật│
                       │ - compute_signature(req,ts,uid,prompt)   │
                       │ - POST chat.z.ai/api/v2/chat/completions │
                       │ - stream SSE response trả về             │
                       └────────────────────┬────────────────────┘
                                            │
                                            │ translate_stream()
                                            ▼
                                   OpenAI SSE / Anthropic SSE
```

## Component chính

### `ZaiSession`

Giữ 1 Chromium browser dùng chung, mở context mới cho mỗi lần capture.

- `asyncio.Lock` đảm bảo 1 prompt/lượt — browser không chạy song song được.
- `_capture_captcha()`: mở fresh context (inject cookie `token` từ JWT), goto `chat.z.ai`, fill `"#chat-input"` bằng placeholder `"_"` rồi Enter. Một route handler bắt request `/api/v2/chat/completions` để **lấy `captcha_verify_param` + query metadata (requestId, timestamp, user_id)**, sau đó `route.abort()` — request placeholder không bao giờ được gửi đi thật. Retry 1 lần nếu không thấy `#chat-input`.
- `chat_stream()`: nhận captcha đã capture, swap `body.messages[-1].content` thành prompt thật, tự tính `x-signature` bằng `compute_signature()`, rồi POST lại bằng httpx và stream SSE trả về.

### Vì sao capture-and-replay (không phải UI automation)

Browser chỉ cần thiết cho đúng một thứ: `captcha_verify_param` của Aliyun V3 (cần `AccessKeySecret` server-side để sinh — xem `04-captcha-analysis.md`). Mọi thứ khác (`x-signature`, body) Python tự dựng được. Nên thay vì gõ prompt thật vào UI rồi hook stream về, server lấy captcha ra rồi replay request thẳng bằng httpx — đơn giản và ít điểm gãy hơn.

> Lưu ý: trong code còn `HOOK_SCRIPT` (hook `window.fetch` + `resp.body.tee()` + `__zaiPushChunk`) từ strategy UI-automation cũ. Hiện **không được inject** ở flow nào — là dead code, sẽ dọn sau.

### `messages_to_prompt(messages, tools)`

Collapse OpenAI messages array → 1 prompt string. Format:
```
[System instructions]
<tool prompt nếu có>

[System instructions]
<system message từ user>

[User]
<content>

[Assistant]
<previous reply hoặc tool_calls block>

[Tool result: tool_name]
<output>

[User]
<latest>
```

GLM-5.1 đủ tốt để follow format này — đây là format các provider DeepSeek/Qwen đều dùng cho non-native tool calling.

### `ContentStreamParser`

Stream parser xử lý 2 loại tag trong `delta_content` của z.ai:

- `<think>...</think>` → emit dạng `reasoning_content` (collapse trong IDE)
- `<tool_call>...</tool_call>` → emit dạng `tool_calls` (chỉ khi `has_tools=True`)

Trick: phải hold back tail của buffer để tránh emit `<` rời rạc khi tag đang dở. State machine với `_safe_emit_len()` lo việc này.

### `translate_stream()`

Adapter z.ai SSE → OpenAI SSE. Map `phase`:

| z.ai phase | OpenAI delta field |
|---|---|
| `thinking` | `reasoning_content` |
| `answer` (no tool) | `content` |
| `answer` (tool detected) | `tool_calls` |
| `other` (chứa usage) | gắn vào final chunk |
| `done` | bỏ qua (handled bằng end-of-loop) |

### `translate_stream_anthropic()`

Wrap output của `translate_stream()` lại lần nữa thành Anthropic Messages SSE format. Khác biệt chính:

- Named events (`event: message_start\ndata: {...}\n\n`)
- `content_block_start` / `content_block_delta` / `content_block_stop` cho mỗi block (text hoặc tool_use)
- `tool_use` block: tên + args truyền dần qua `input_json_delta`
- `message_delta` cuối có `stop_reason`: `end_turn` hoặc `tool_use`

Index management: text block index 0, tool_use blocks 1, 2, 3... Mỗi block phải start/stop đúng order.

## Endpoints

### `GET /v1/models`
Trả `glm-5.1` để client biết tên model.

### `POST /v1/chat/completions` (OpenAI)
- Stream: SSE chuẩn OpenAI
- Non-stream: collect chunks → trả full response object

### `POST /v1/messages` (Anthropic)
- Stream: SSE named events Anthropic
- Non-stream: trả `{type: "message", content: [...]}` với content blocks

### `POST /v1/responses` (OpenAI Responses)
- Dùng cho Codex CLI. Convert `input` + `instructions` → messages, `tools` (flat schema) → chat tools, rồi build prompt như các endpoint khác.
- Stream: SSE sequence event chuẩn Responses API (`response.output_item.added`, `output_text.delta`, `function_call_arguments.delta`...).
- Non-stream: drain stream → build response object với `output[]`.

## Limit hiện tại

- **Concurrency = 1**: lock toàn cục. Multi-user phải tách thành browser pool.
- **Image input**: chưa support — cần reverse upload endpoint của z.ai.
- **Native z.ai tools** (web_search, deep_research): có thể gọi qua `mcp_servers` field nhưng chưa expose ra OpenAI/Anthropic API.
- **Account JWT**: đọc từ `.env` (`ZAI_BEARER`). Hết hạn phải re-login Google → cập nhật `.env` manual.
- **Rate limit của z.ai**: không có queue/retry, request fail thì fail.
