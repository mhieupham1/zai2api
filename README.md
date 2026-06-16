# lab-zai

Reverse-engineer chat.z.ai (GLM-5.1) and expose nó như local API server tương thích OpenAI + Anthropic.

## Dự án có gì

```
lab-zai/
├── src/                          # Code production
│   ├── zai_client.py             # Tự sinh x-signature, gọi API thuần
│   ├── zai_server.py             # FastAPI server: /v1/chat/completions + /v1/messages
│   └── verify_signature.py       # Test vector — xác nhận signature crack đúng
│
├── experiments/                  # Script khám phá, không dùng cho production
│   ├── playwright_capture.py     # Dùng Playwright bắt captcha_verify_param
│   ├── zai_auto.py               # End-to-end qua Playwright
│   ├── level1_replay.py          # Test replay InitCaptchaV3
│   ├── level1_verify_replay.py   # Test replay VerifyCaptchaV3
│   ├── gen_captcha_param.py      # Decode/encode captcha_verify_param
│   ├── probe_sse.py              # Dump SSE chunks để hiểu phase=thinking/answer
│   ├── test_tools.py             # Test mcp_servers + tools field
│   ├── zai_chat.py / zai_chat_curl.sh  # Snapshots ban đầu
│   └── call_zai_completions.py   # Snapshot trước khi crack signature
│
├── captures/                     # Dữ liệu raw từ DevTools
│   ├── curl*.txt                 # curl-format network requests
│   └── index-Bk-czBCh.js         # Frontend bundle của chat.z.ai
│
├── docs/                         # Tài liệu chi tiết
│   ├── architecture.md           # Kiến trúc tổng thể server
│   ├── reverse-engineering.md    # Chi tiết quá trình crack signature
│   ├── zai-stack.md              # Công nghệ z.ai dùng
│   └── usage.md                  # Hướng dẫn chạy + plug vào IDE
│
├── requirements.txt
└── README.md
```

## Quick start

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium

# Tạo .env từ template rồi điền ZAI_BEARER (lấy từ DevTools sau khi login z.ai)
cp .env.example .env
python src/zai_server.py
```

Server chạy ở `http://localhost:8088`.

## Endpoints

- `GET /v1/models` — list model
- `POST /v1/chat/completions` — OpenAI-compatible (Cline, Cursor, Continue)
- `POST /v1/messages` — Anthropic-compatible (Claude Code)
- `POST /v1/responses` — OpenAI Responses API (Codex CLI)

Xem `docs/06-usage.md` để biết cách plug vào từng client.

## Hai chế độ sử dụng

Server tự phân loại theo request, không cần chạy 2 instance riêng:

| Chế độ | Khi nào | Độ tin cậy |
|---|---|---|
| **Chat thuần** | Request KHÔNG gửi `tools` (hỏi đáp, viết code dán tay qua IDE) | Ổn định |
| **Tool calling** | Request CÓ gửi `tools` (agent tự code: Codex, Claude Code agent mode, Cline) | Hên xui — xem giới hạn dưới |

### ⚠ Giới hạn tool calling

API gốc `chat.z.ai/api/v2/chat/completions` là **chat thuần, không có tool calling native**. Server giả lập tool call bằng prompt engineering: inject system prompt dạy model in ra `<tool_call>{...}</tool_call>`, rồi parse ngược khỏi stream thành `tool_calls` chuẩn.

Cách này **không đáng tin** cho client agentic vì:

1. **GLM-5.1 không follow format `<tool_call>` ổn định** — đây là giới hạn của model, không vượt qua được bằng prompt. Đôi khi model nhả preamble ("Để tôi xem cấu trúc dự án...") rồi quên emit block tool call → agent đứng im vì không có tool nào để thực thi.
2. **Prefill `<tool_call>\n` không cứu được** — z.ai không honor prefill ổn định, model vẫn có thể bỏ qua.

Đã thử cải thiện: gỡ mâu thuẫn trong `TOOL_SYSTEM_TEMPLATE` (trước đây bắt "ENTIRE response phải là 1 block duy nhất", xung đột với chỉ thị "gửi preamble trước" của Codex → giờ cho phép preamble nhưng bắt buộc kèm block). Có tăng tỉ lệ hit nhưng **vẫn hên xui**, không đảm bảo cho production agentic.

**Khuyến nghị:** dùng server này cho chat / hỏi đáp / viết code dán tay. Với agent tự code, tool calling chỉ ở mức thử nghiệm — retry hoặc phrasing prompt rõ "use the tool to..." giúp tăng hit rate.

## Quá trình reverse engineering tóm tắt

1. Bắt request `chat.z.ai/api/v2/chat/completions` từ DevTools
2. Tìm hàm sinh `x-signature` (`aV` trong bundle JS)
3. Decode obfuscator `wl()` để lấy SECRET, key template
4. Test vector khớp 100% → signature đã crack
5. Aliyun Captcha V3 không bypass thuần Python được → dùng Playwright
6. Build server dịch SSE z.ai sang OpenAI/Anthropic format

Chi tiết ở `docs/reverse-engineering.md`.

## Cảnh báo

- `ZAI_BEARER` trong `.env` là JWT thật của tài khoản — `.env` đã ignore trong `.gitignore`, **đừng commit lên public repo**. Chỉ commit `.env.example` (placeholder).
- File `captures/curl*.txt` chứa cookies + JWT, đã ignore trong `.gitignore`
- Dùng cho mục đích học tập / cá nhân; vi phạm ToS của z.ai nếu deploy public.
