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

# Cập nhật BEARER token trong src/zai_client.py (lấy từ DevTools sau khi login z.ai)
python src/zai_server.py
```

Server chạy ở `http://localhost:8088`.

## Endpoints

- `GET /v1/models` — list model
- `POST /v1/chat/completions` — OpenAI-compatible (Cline, Cursor, Continue)
- `POST /v1/messages` — Anthropic-compatible (Claude Code)

Xem `docs/usage.md` để biết cách plug vào từng client.

## Quá trình reverse engineering tóm tắt

1. Bắt request `chat.z.ai/api/v2/chat/completions` từ DevTools
2. Tìm hàm sinh `x-signature` (`aV` trong bundle JS)
3. Decode obfuscator `wl()` để lấy SECRET, key template
4. Test vector khớp 100% → signature đã crack
5. Aliyun Captcha V3 không bypass thuần Python được → dùng Playwright
6. Build server dịch SSE z.ai sang OpenAI/Anthropic format

Chi tiết ở `docs/reverse-engineering.md`.

## Cảnh báo

- `BEARER` JWT là JWT thật của tài khoản — **đừng commit lên public repo**
- File `captures/curl*.txt` chứa cookies + JWT, đã ignore trong `.gitignore`
- Dùng cho mục đích học tập / cá nhân; vi phạm ToS của z.ai nếu deploy public.
