# Server Architecture

`src/zai_server.py` — single-file FastAPI server bridge giữa OpenAI/Anthropic API và chat.z.ai web UI.

## Sơ đồ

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
                                   └────────┬─────────┘
                                            │
                                            │ messages_to_prompt()
                                            ▼
                                   ┌──────────────────┐
                                   │  ZaiSession      │
                                   │  (singleton)     │
                                   │                  │
                                   │  - Playwright    │
                                   │  - 1 page open   │
                                   │  - asyncio.Lock  │
                                   └────────┬─────────┘
                                            │
                                            │ page.fill("#chat-input", prompt)
                                            │ page.press("#chat-input", "Enter")
                                            ▼
                                   ┌──────────────────┐
                                   │  chat.z.ai page  │
                                   │  (real frontend) │
                                   │                  │
                                   │  - Solves        │
                                   │    Aliyun        │
                                   │    captcha       │
                                   │  - Computes      │
                                   │    x-signature   │
                                   │  - Sends real    │
                                   │    request       │
                                   └────────┬─────────┘
                                            │
                                            │ window.fetch hooked
                                            │ resp.body.tee()
                                            ▼
                                   ┌──────────────────┐
                                   │  __zaiPushChunk  │
                                   │  (Python <- JS)  │
                                   └────────┬─────────┘
                                            │
                                            ▼
                                   ┌──────────────────┐
                                   │  asyncio.Queue   │
                                   └────────┬─────────┘
                                            │
                                            │ translate_stream()
                                            ▼
                                   OpenAI SSE / Anthropic SSE
```

## Component chính

### `ZaiSession`

Persistent Chromium session.

- 1 browser, 1 context (cookie `token` injected từ JWT bearer của bạn), 1 page open `chat.z.ai`.
- `asyncio.Lock` đảm bảo 1 prompt/lượt — vì page chỉ có 1 chat-input.
- `_warm()` reload page trước mỗi prompt để get fresh chat session.

### `HOOK_SCRIPT` (JS injected)

```js
const [a, b] = resp.body.tee();
// a → drain qua __zaiPushChunk → Python queue
// b → trả lại page để UI render bình thường
```

`tee()` là Streams API — split ReadableStream thành 2 stream độc lập, không buffer toàn bộ. Nhờ đó:
- Python nhận chunk realtime
- Page UI vẫn hoạt động (z.ai không phát hiện gì lạ)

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

## Limit hiện tại

- **Concurrency = 1**: lock toàn cục. Multi-user phải tách thành browser pool.
- **Image input**: chưa support — cần reverse upload endpoint của z.ai.
- **Native z.ai tools** (web_search, deep_research): có thể gọi qua `mcp_servers` field nhưng chưa expose ra OpenAI/Anthropic API.
- **Account JWT**: hardcode trong `zai_client.py`. Hết hạn phải re-login Google → cập nhật manual.
- **Rate limit của z.ai**: không có queue/retry, request fail thì fail.
