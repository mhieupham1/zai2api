# Công nghệ & lớp bảo vệ của chat.z.ai

Tài liệu này liệt kê tất cả các công nghệ z.ai dùng cho frontend và lớp bảo vệ API mà mình đã quan sát được khi reverse engineer.

## 1. Frontend stack

| Thành phần | Công nghệ |
|---|---|
| Framework | **Svelte 5** (thấy class `svelte-1k62fay`, syntax `runes` `$`) |
| Build tool | **Vite** (file `index-Bk-czBCh.js`, content hash `Bk-czBCh`) |
| Code splitting | `__vite__mapDeps` với hàng trăm chunk lazy-loaded |
| CSS | Tailwind (class kiểu `dark:bg-gray-900`, `placeholder:text-white/40`) |
| Markdown / code | KaTeX, Mermaid, Monaco Editor (CodeEditorImpl) |
| File viewer | PDF.js, jszip, XlsxUniverViewer, DocxViewer, PptxViewer |
| HTTP | `fetch` thuần được wrap trong `jquery.min.js` (legacy) + `browser-sdk.js` (Aliyun RUM) |
| Crypto lib | **js-sha256** (`oS.hmac(...)`) |
| User-agent parser | UAParser.js |
| UUID | hand-rolled v4 |
| State | Svelte stores |

## 2. API endpoint

| Endpoint | Mục đích |
|---|---|
| `POST /api/v2/chat/completions` | Streaming SSE từ GLM model |
| `GET /api/v1/chats/{id}` | Load chat history |
| `GET /api/v1/chats/?page=1&type=default` | List chat sidebar |
| `POST /api/v1/chats/` | Tạo chat mới |
| `POST /api/chat/continue` | Tiếp tục một message bị cắt ngang |
| `GET /api/models` | Danh sách model |
| `GET /api/config` | Config tài khoản |

`x-region: overseas` header cho biết cluster Singapore. `x-fe-version: prod-fe-1.1.46` là version frontend đang chạy.

## 3. Lớp bảo vệ API

z.ai dùng **5 lớp** bảo vệ chồng lên nhau cho endpoint chat completions:

### Lớp 1 — JWT Bearer

- Cookie `token` chứa JWT ES256, payload `{id, email}`
- Cùng giá trị xuất hiện trong query string `?token=...` (kỳ lạ, redundant)
- Nội dung không có `exp`, nhưng server có thể vẫn áp expiry phía họ
- Thuật toán ES256: server giữ public key, không thể forge

### Lớp 2 — `x-signature` (HMAC nested)

Crack được hoàn toàn. Xem chi tiết ở `03-signature-crack.md`.

```
SECRET     = "key-@@@@)))()((9))-xxxx&&&%%%%%"  // 31 chars, hardcode trong JS
window     = floor(timestamp_ms / 300_000)       // xoay mỗi 5 phút
inner_key  = HMAC_SHA256(SECRET, str(window)).hex()
sorted_payload = "requestId,<uuid>,timestamp,<ms>,user_id,<uuid>"
msg        = sorted_payload + "|" + base64(prompt) + "|" + timestamp
x-signature = HMAC_SHA256(inner_key, msg).hex()
```

Ý đồ thiết kế:
- Time-bound: signature chỉ valid trong cửa sổ 5 phút
- Bound vào prompt + request ID + user ID → không thể replay sang request khác
- HMAC lồng → nếu chỉ leak `inner_key`, chỉ valid 5 phút

### Lớp 3 — Captcha Aliyun V3 ("traceless")

- Scene `didk33e0` của z.ai trên Aliyun
- Không có UI challenge (silent), nhưng record behavior signal trong vài giây
- Body field `captcha_verify_param` = base64 JSON của:
  ```json
  {
    "sceneId": "didk33e0",
    "certifyId": "<one-shot ID>",
    "isSign": true,
    "securityToken": "<server-issued token>",
    "deviceToken": "<encrypted fingerprint>"
  }
  ```
- `deviceToken`: pack canvas/webgl/audio/font fingerprint + encrypted (xem `04-captcha-analysis.md`)
- `certifyId`: cấp bởi `InitCaptchaV3`, validate bởi `VerifyCaptchaV3`, **dùng được 1 lần**
- `securityToken`: chỉ có sau khi Verify success
- `AccessKeySecret` để sign request lên Aliyun **nằm ở backend của z.ai**, không lộ trong JS

### Lớp 4 — Fingerprint / RUM

- Aliyun ARMS (`j2c03hoppk-default-cn.rum.aliyuncs.com`) thu thập:
  - Click events (`event_type:"action"`, `type:"click"`)
  - Resource timing (DNS, TCP, TLS, TTFB)
  - Route changes
- Tracking pixel `sdata.chatglm.cn/frontend/zai/e.gif` cho events business
- Query string của `/api/v2/chat/completions` chứa ~30 trường browser fingerprint:
  - `screen_width`, `screen_height`, `viewport_size`, `pixel_ratio`, `color_depth`
  - `timezone`, `timezone_offset`, `language`, `languages`
  - `user_agent`, `is_mobile`, `is_touch`, `max_touch_points`
  - `local_time`, `utc_time`, `signature_timestamp`
  - `current_url`, `pathname`, `referrer`, `title`
- Server có thể cross-check các trường này với UA + cookies

### Lớp 5 — WAF / Anti-bot cookies

Cookie do Aliyun WAF set:
- `acw_tc` — Aliyun anti-crawler token (dynamic)
- `cdn_sec_tc` — CDN security token
- `ssxmod_itna`, `ssxmod_itna2` — anti-replay token (chữ ký + timestamp)
- `_nb_ioWEgULi`, `_c_WBKFRo` — fingerprint cookie

Cookie này bị refresh trên mỗi response, hết hạn ngắn. Server có thể từ chối request thiếu chúng hoặc có giá trị quá cũ.

## 4. SSE response format

```
data: {"type":"chat:completion","data":{"delta_content":"...","phase":"thinking"}}

data: {"type":"chat:completion","data":{"delta_content":"...","phase":"answer"}}

data: {"type":"chat:completion","data":{"phase":"other","usage":{...}}}

data: {"type":"chat:completion","data":{"phase":"done","done":true}}
```

Phase enum:
- `thinking` — chain of thought
- `answer` — câu trả lời thật
- `other` — usage stats
- `done` — kết thúc stream

Khi GLM gọi tool (web_search, image_generation, ...), block dạng:
```
{"data": {"phase": "answer", "tool_calls": [{...}], ...}}
```

Các tool z.ai support sẵn (server-managed, không phải client-defined):
- `advanced-search`
- `deep_research`
- `general_agent`
- `image_search`
- `web_search`
- `web_dev`

Field `mcp_servers` trong request body để chọn tool nào enable.

## 5. Model lineup

Quan sát từ JS:
- `GLM-5.1` — flagship (default)
- `GLM-5` — older
- `GLM-4.5V` — Vision Language Model (multimodal)
- Có pipeline `vlm_tools_enable`, `vlm_web_search_enable`, `vlm_website_mode` cho VLM
- `glm_4_plus`, `glm_4_air` (qua API official, không phải web)

## 6. Quan sát kiến trúc

z.ai đặt backend **giữa** Aliyun Captcha SDK và GLM model. Frontend gọi:

```
[Browser] ── captcha_verify_param ──→ [z.ai backend] ── (verify với Aliyun) ──→ [GLM model]
```

z.ai backend tự sign request lên Aliyun bằng `AccessKeySecret` (không lộ ra frontend). Đây là lý do mình không thể forge `securityToken` được — phải để frontend thật làm bước này.

## 7. Có thể bypass / không bypass

| Lớp | Bypass được? |
|---|---|
| 1 — JWT | Không (cần OAuth login) |
| 2 — `x-signature` | **Có**, hoàn toàn |
| 3 — Captcha | Không thuần Python; phải dùng browser thật (Playwright) |
| 4 — Fingerprint query | Có, fake giá trị tĩnh đủ qua được |
| 5 — WAF cookies | Có, copy từ session thật, refresh khi hết hạn |

→ Approach mình chọn: dùng Playwright để frontend thật xử lý lớp 3 (và một phần lớp 4-5), Python tự sign lớp 2.
