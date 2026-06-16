# Cách dùng

## Setup lần đầu

```bash
cd /Users/hieu/WebstormProjects/lab-zai
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
```

## Cập nhật JWT bearer

Secret đọc từ file `.env` (xem `.env.example`). Lần đầu: `cp .env.example .env` rồi điền. Khi token hết hạn:

1. Mở `chat.z.ai` đăng nhập bằng Google
2. F12 → Application → Cookies → `chat.z.ai` → copy giá trị cookie `token`
3. Cập nhật `.env`:
   ```
   ZAI_BEARER=eyJhbGc...new...
   ```

`ZAI_USER_ID` cũng nằm trong `.env` — chỉ cần đổi nếu bạn dùng tài khoản khác (decode JWT body sẽ thấy field `id`).

## Chạy server

```bash
source .venv/bin/activate
python src/zai_server.py
```

Server lắng nghe `http://localhost:8088`. Lần đầu start sẽ mở 1 Chromium headless, navigate `chat.z.ai`, log `[zai] session ready` rồi mới sẵn sàng.

Để debug:
```bash
# Chạy với headed browser xem nó làm gì
# (sửa dòng cuối zai_server.py: ZaiSession(headless=False))
```

## Test bằng curl

**OpenAI streaming**:
```bash
curl -N http://localhost:8088/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "glm-5.1",
    "stream": true,
    "messages": [{"role": "user", "content": "viết hàm fibonacci"}]
  }'
```

**Anthropic streaming**:
```bash
curl -N http://localhost:8088/v1/messages \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "glm-5.1",
    "max_tokens": 1024,
    "stream": true,
    "messages": [{"role": "user", "content": "viết hàm fibonacci"}]
  }'
```

**OpenAI tool calling**:
```bash
curl -N http://localhost:8088/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "glm-5.1",
    "stream": true,
    "messages": [{"role": "user", "content": "Hà Nội đang bao nhiêu độ?"}],
    "tools": [{
      "type": "function",
      "function": {
        "name": "get_weather",
        "description": "Lấy thời tiết hiện tại của 1 thành phố",
        "parameters": {
          "type": "object",
          "properties": {"city": {"type": "string"}},
          "required": ["city"]
        }
      }
    }]
  }'
```

## Plug vào IDE

### Cline / Continue / Cursor (OpenAI compatible)

Settings → Provider:
```
Provider:    OpenAI Compatible
Base URL:    http://localhost:8088/v1
API Key:     bất-kỳ-chuỗi-nào
Model:       glm-5.1
```

### Claude Code

Sửa `~/.claude/settings.json`:
```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://localhost:8088",
    "ANTHROPIC_AUTH_TOKEN": "any-string",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "glm-5.1",
    "ANTHROPIC_DEFAULT_SONNET_MODEL": "glm-5.1",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-5.1"
  }
}
```

Restart Claude Code.

## Troubleshoot

**`[!] chat-input not found — token may be expired`**
→ JWT hết hạn. Capture lại token từ browser, update `ZAI_BEARER` trong `.env`.

**`FRONTEND_CAPTCHA_REQUIRED` / `verify_failed`**
→ Captcha bị flag. Server mở fresh context mỗi request rồi (capture-and-replay). Nếu vẫn lỗi: chạy headed mode xem có CAPTCHA popup yêu cầu giải tay không.

**Stream rất chậm**
→ Mỗi prompt có overhead 5-10s vì Playwright phải reload page. Để giảm: bỏ `_warm()` trong `chat_stream`, chấp nhận rủi ro session bị "stuck" ở message cũ.

**Server bị treo sau lỗi**
→ `asyncio.Lock` không release nếu exception. Restart server.

**Tool calling không trigger**
→ GLM-5.1 đôi khi không follow format `<tool_call>` ở turn đầu. Phrasing prompt rõ "use the tool to..." giúp tăng hit rate. Hoặc retry.

**Claude Code báo lỗi format**
→ Bật log SSE thật để xem event order: `curl -N http://localhost:8088/v1/messages ...`. So sánh với format Anthropic chính thức trong [docs/05-server-architecture.md](05-server-architecture.md).
