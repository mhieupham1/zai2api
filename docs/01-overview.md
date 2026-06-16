# lab-zai — Tổng quan

## Dự án này là gì

Một thí nghiệm reverse-engineer **chat.z.ai** (chatbot GLM-5.1 / GLM-5 của Zhipu AI) để biến nó thành một backend tương thích với OpenAI và Anthropic API. Mục tiêu chính là **học**: hiểu cách một web app production bảo vệ API endpoint của họ và xây lại nó từ con số 0.

## Đã làm được những gì

1. **Phân tích bundle frontend** (`captures/index-Bk-czBCh.js`, ~2.6MB minified+obfuscated) để tìm ra:
   - Hàm tạo `x-signature` (HMAC-SHA256 lồng nhau, key xoay theo cửa sổ 5 phút)
   - Format `sortedPayload` đưa vào HMAC
   - SECRET hardcode trong JS
   - Cách obfuscator `wl(idx, key)` hoạt động (RC4 + base64 string array)

2. **Crack `x-signature` end-to-end**: Python tự sinh chữ ký khớp 100% với chữ ký thật do browser tạo, không cần Playwright cho phần này.

3. **Phân tích captcha Aliyun V3**: confirm `certifyId` là one-shot, `securityToken` chỉ có sau khi `VerifyCaptchaV3` pass, và phần này không bypass được vì cần `AccessKeySecret` của z.ai (server-side).

4. **Browser automation với Playwright**: dùng Chromium headless để frontend tự giải captcha, mình hook `window.fetch` để lấy SSE stream về Python.

5. **OpenAI-compatible server** (`src/zai_server.py`):
   - `GET /v1/models`
   - `POST /v1/chat/completions` (streaming + non-streaming)
   - Tách `phase=thinking` → `delta.reasoning_content`, `phase=answer` → `delta.content`
   - Tool calling qua prompt injection (Cline / Cursor / Continue compatible)
   - Strip `<think>...</think>` ngẫu nhiên model emit ra giữa answer phase

6. **Anthropic-compatible endpoint**: `POST /v1/messages` cho Claude Code và bất kỳ client Anthropic nào.

7. **OpenAI Responses endpoint**: `POST /v1/responses` cho Codex CLI (convert `input`/`instructions`/`tools` → prompt, trả về sequence event chuẩn Responses API).

## Cấu trúc thư mục

```
lab-zai/
├── README.md                # Hướng dẫn chạy nhanh
├── requirements.txt
├── docs/                    # Tài liệu (file này nằm ở đây)
│   ├── 01-overview.md
│   ├── 02-zai-tech-stack.md
│   ├── 03-signature-crack.md
│   ├── 04-captcha-analysis.md
│   ├── 05-server-architecture.md
│   ├── 06-usage.md
│   └── 07-roadmap.md
├── src/                     # Code production
│   ├── zai_client.py        # Library: signature + body builder
│   └── zai_server.py        # FastAPI server (OpenAI + Anthropic)
├── experiments/             # Scripts khám phá one-off (không cần để chạy server)
│   ├── verify_signature.py
│   ├── probe_sse.py
│   ├── playwright_capture.py
│   ├── level1_replay.py
│   ├── level1_verify_replay.py
│   ├── zai_auto.py
│   ├── zai_chat.py
│   ├── call_zai_completions.py
│   ├── gen_captcha_param.py
│   └── test_tools.py
└── captures/                # Dữ liệu thô để nghiên cứu
    ├── index-Bk-czBCh.js    # Frontend bundle của chat.z.ai
    ├── curl.txt             # Curl đầu tiên capture từ DevTools
    ├── curl-gen.txt
    ├── curl-how-old-are-you.txt
    └── curl-new-you-are-smart.txt
```

## Lộ trình học gợi ý

Đọc theo thứ tự để theo dõi quá trình reverse:

1. `docs/02-zai-tech-stack.md` — z.ai dùng những gì để bảo vệ API
2. `docs/03-signature-crack.md` — quá trình phá `x-signature`
3. `docs/04-captcha-analysis.md` — vì sao captcha không bypass được, hướng đi Playwright
4. `docs/05-server-architecture.md` — server hoạt động ra sao, từ Playwright → SSE → OpenAI/Anthropic

## Disclaimer

Đây là dự án nghiên cứu cá nhân, không phải sản phẩm thương mại. Sử dụng vi phạm Terms of Service của z.ai có thể dẫn đến ban tài khoản. Nếu cần dùng GLM cho công việc thật, hãy đăng ký API chính thức tại `open.bigmodel.cn` hoặc `api.z.ai`.
