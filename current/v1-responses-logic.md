# Logic hiện tại của `POST /v1/responses`

File: `src/zai_server.py`

Đây là endpoint tương thích OpenAI Responses API, dùng cho Codex CLI. Bên dưới là pipeline xử lý từ lúc nhận request đến lúc trả stream về client.

## Pipeline tổng quát

```
Codex client
    │  POST /v1/responses  { model, instructions, input, tools, stream }
    ▼
responses_endpoint()                              [zai_server.py:1757]
    │ 1. Parse body
    │ 2. responses_input_to_messages()            [zai_server.py:1305]
    │    Responses-API input → chat-style messages
    │ 3. responses_tools_to_chat_tools()          [zai_server.py:1365]
    │    Flat tool schema → nested OpenAI tool schema
    │ 4. messages_to_prompt()                     [zai_server.py:469]
    │    Collapse messages + tools thành 1 prompt string
    │ 5. Stream → responses_stream()              [zai_server.py:1662]
    │    Non-stream → drain rồi build response object
    ▼
ZaiSession.chat_stream(prompt)                    [zai_server.py:239]
    │ Capture-and-replay (KHÔNG gõ prompt thật vào UI):
    │ - _capture_captcha(): fill "_" vào #chat-input, route handler
    │   bắt /completions lấy captcha + metadata rồi route.abort()
    │ - swap body.messages[-1].content = prompt thật
    │ - compute_signature(req_id, ts, user_id, prompt)
    │ - POST lại bằng httpx, stream SSE response trả về
    ▼
Z.ai SSE chunks (phase=thinking | answer | other)
    ▼
ResponsesStreamBuilder                            [zai_server.py:1388]
    │ Build sequence event chuẩn Responses-API
    ▼
SSE → Codex client
```

## 1. Nhận request — `responses_endpoint`

Vị trí: `zai_server.py:1757`

Đọc các trường:
- `model` (default `glm-5.1`)
- `instructions` — system prompt
- `input` — string hoặc list các content items
- `stream` — default `True`
- `tools` — Responses-API tool definitions (flat schema)

## 2. Convert `input` + `instructions` → messages — `responses_input_to_messages`

Vị trí: `zai_server.py:1305`

| Input shape | Output |
|---|---|
| `instructions` (string) | `{role: system, content: instructions}` |
| `input` là string | `{role: user, content: input}` |
| `input` là list, item.type = `message` | `{role, content}` (gộp `input_text`/`output_text`/`text`/`input_image` thành text) |
| item.type = `function_call` | `{role: assistant, tool_calls: [{id, function: {name, arguments}}]}` |
| item.type = `function_call_output` | `{role: tool, tool_call_id, content: output}` |
| item.type = `reasoning` | bỏ qua (model regenerate mỗi turn) |

## 3. Convert tools — `responses_tools_to_chat_tools`

Vị trí: `zai_server.py:1365`

Responses-API dùng schema phẳng:
```json
{ "type": "function", "name": "...", "description": "...", "parameters": {...} }
```

Chuyển sang OpenAI Chat Completions schema lồng:
```json
{ "type": "function", "function": { "name": "...", "description": "...", "parameters": {...} } }
```

## 4. Build prompt — `messages_to_prompt`

Vị trí: `zai_server.py:469`

Gộp messages thành 1 string với section header. Nếu có tools, inject `TOOL_SYSTEM_TEMPLATE` (`zai_server.py:347`) làm system block đầu tiên.

```
[System instructions]
<tool prompt — list tools dưới dạng JSON + format <tool_call>...</tool_call>>

[System instructions]
<user-provided system>

[User]
<user content>

[Assistant]
<previous assistant text + <tool_call> blocks nếu có>

[Tool result: <name>]
<tool output>
```

## 5a. Streaming branch — `responses_stream`

Vị trí: `zai_server.py:1662`

Khởi tạo `ResponsesStreamBuilder` (`zai_server.py:1388`) — quản lý state:
- `response_id`, `created`, `model`
- `output_index`, `seq` (sequence_number tự tăng)
- `reasoning_started`, `reasoning_item_id`, `reasoning_acc`
- `text_started`, `text_item_id`, `text_acc`
- `usage`, `had_tool_call`, `completed_items[]`

Gọi `session.chat_stream(prompt)` → đọc SSE chunks từ z.ai. Mỗi chunk có `phase` và `delta_content`.

### Mapping z.ai SSE → Responses events

| z.ai event | Builder action | Events emitted |
|---|---|---|
| `phase == "thinking"`, có `delta_content` | `reasoning_delta(text)` | `output_item.added` (type=reasoning, lần đầu) → `reasoning_summary_part.added` (lần đầu) → `reasoning_summary_text.delta` |
| `phase == "answer"`, `kind == text` | `text_delta(text)` | (Đóng reasoning trước nếu đang mở) → `output_item.added` (type=message, lần đầu) → `content_part.added` (lần đầu) → `output_text.delta` |
| `phase == "answer"`, `kind == reasoning` | `reasoning_delta(text)` | Như trên (vài model emit reasoning trong phase answer) |
| `phase == "answer"`, `kind == tool_call` | `emit_tool_call(tc)` | (Đóng reasoning + text trước) → `output_item.added` (type=function_call) → `function_call_arguments.delta` → `function_call_arguments.done` → `output_item.done` |
| `phase == "other"`, có `usage` | Lưu vào `builder.usage` | (không emit) |
| Có `error` trong data | Emit text delta báo error → completed | `output_text.delta` + completed events |

### Tách text vs tool_call — `ContentStreamParser`

Vị trí: `zai_server.py:549`

`phase=answer` có thể chứa `<tool_call>{...}</tool_call>` xen kẽ text. Parser ăn từng chunk, tách thành tuple `(kind, value)` với `kind` là `text` | `reasoning` | `tool_call`. Cần buffer vì `<tool_call>` có thể bị cắt giữa 2 chunk.

### Sequence event đầy đủ một turn (text-only)

```
event: response.created
event: response.in_progress

# (Nếu có thinking)
event: response.output_item.added           item={type:reasoning, summary:[]}
event: response.reasoning_summary_part.added
event: response.reasoning_summary_text.delta  (lặp)
event: response.reasoning_summary_text.done
event: response.reasoning_summary_part.done
event: response.output_item.done            item={type:reasoning, summary:[{summary_text}]}

# Text answer
event: response.output_item.added           item={type:message, role:assistant, content:[]}
event: response.content_part.added          part={type:output_text, text:""}
event: response.output_text.delta            (lặp)
event: response.output_text.done            text=<full>
event: response.content_part.done           part={type:output_text, text:<full>}
event: response.output_item.done            item={type:message, content:[{output_text}]}

event: response.completed                    response={..., output:[reasoning_item, message_item], usage}
```

### Sequence event khi có tool call

Tool call được phát giữa stream:
```
... reasoning events ...
... text events (nếu có text trước tool_call) ...

event: response.output_item.added            item={type:function_call, call_id, name, arguments:"", status:in_progress}
event: response.function_call_arguments.delta delta=<args_json>
event: response.function_call_arguments.done arguments=<args_json>
event: response.output_item.done             item={type:function_call, ..., status:completed}

event: response.completed
```

### Tap debug

Set env `ZAI_RESPONSES_TAP=/path/to/file` → server append toàn bộ SSE output ra file để inspect (không ảnh hưởng client).

## 5b. Non-streaming branch

Cùng endpoint, khi `stream == False`:
1. Drain `session.chat_stream(prompt)`
2. Parse từng z.ai chunk, gom:
   - `text_parts[]` từ `phase=answer` text
   - `tool_calls[]` từ `<tool_call>` blocks
3. Build response object:
   ```json
   {
     "id": "resp_...",
     "object": "response",
     "created_at": <ts>,
     "model": "...",
     "status": "completed",
     "output": [
       { "type": "message", "role": "assistant", "content": [{"type":"output_text", "text": "..."}] },
       { "type": "function_call", "call_id": "...", "name": "...", "arguments": "..." }
     ],
     "usage": { "input_tokens": 0, "output_tokens": 0, "total_tokens": 0 }
   }
   ```
   (Hiện chưa parse usage cho non-stream branch — luôn return zeros.)

## 6. Backend Z.ai bridge — `ZaiSession.chat_stream`

Vị trí: `zai_server.py:239` (capture tại `_capture_captcha`, `zai_server.py:146`)

Vì z.ai gắn captcha (Aliyun V3) + x-signature, không gọi thẳng API được. Strategy: **capture-and-replay** — browser chỉ dùng để lấy `captcha_verify_param`, còn request thật thì tự replay bằng httpx.

1. `_capture_captcha()` mở fresh context (inject cookie `token` từ JWT), goto `chat.z.ai`, type placeholder `"_"` vào `#chat-input` rồi Enter.
2. Route handler bắt `POST /api/v2/chat/completions` do browser fire:
   - Lấy `captcha_verify_param` + query metadata (`requestId`, `timestamp`, `user_id`, `chat_id`)
   - `route.abort()` — request placeholder **không bao giờ gửi đi thật**
3. `chat_stream()` nhận captcha đã capture, dựng body mới:
   - `body.messages[-1].content` = real prompt
   - `body.signature_prompt` = real prompt
   - Compute `x-signature` bằng `zai_client.compute_signature(req_id, ts, user_id, prompt)`
   - Nếu prompt chứa `<tool_call>`, prefill thêm `{role: assistant, content: "<tool_call>\n"}`
4. POST lại bằng `httpx.AsyncClient.stream()` thẳng tới `chat.z.ai/api/v2/chat/completions` với captcha + signature mới.
5. `chat_stream()` yield từng SSE line từ response của httpx.

Concurrency: dùng `asyncio.Lock` để chỉ 1 prompt chạy 1 lần (browser không support parallel).

> Lưu ý: `HOOK_SCRIPT` (`window.fetch` hook + `resp.body.tee()` + `__zaiPushChunk` → queue) là tàn dư của strategy UI-automation cũ, **không còn được inject** ở flow nào — dead code.

## Ghi chú lịch sử: bug "underscore placeholder"

Strategy cũ (in-flight body swap qua `route.continue_()`) từng dính bug: dù swap prompt vào body, z.ai vẫn trả lời về placeholder `"_"`. Strategy capture-and-replay hiện tại tránh được vì request placeholder bị `route.abort()` ngay, rồi replay một request hoàn toàn mới với prompt thật.

Nếu vẫn gặp triệu chứng model trả lời về `"_"` với code hiện tại, nguyên nhân **không còn là** body bị bỏ qua nữa — cần kiểm tra response thật của httpx replay (bật `ZAI_RAW_TAP=/path` để dump answer stream ra file, xem `zai_server.py:288`).
