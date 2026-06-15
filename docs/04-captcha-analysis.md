# Captcha (Aliyun Captcha V3)

Lớp bảo vệ thật của z.ai. Không thể bypass trừ khi có browser thật giải nó.

## Pipeline browser thật

Khi user nhấn Send, frontend làm tuần tự:

1. **Init**: `POST https://no8xfe.captcha-open-southeast.aliyuncs.com/`
   - `Action=InitCaptchaV3`, `SceneId=didk33e0`
   - Body kèm `DeviceToken` (~1KB base64) — fingerprint của browser
   - Server trả `CertifyId` (10 ký tự alphanumeric)

2. **Load JS dynamic**: tải `pe.099.<hash>.js` từ `g.alicdn.com` (~445KB obfuscate VM)

3. **Verify**: `POST .../` với `Action=VerifyCaptchaV3`
   - Body có `CertifyId`, `DeviceToken`, `CaptchaVerifyParam` (encrypt fingerprint + behavior)
   - Server trả `VerifyResult: true` + `securityToken`

4. **Encode**: frontend gói `{certifyId, sceneId, isSign:true, securityToken}` → `JSON.stringify` → `btoa` → đặt vào `body.captcha_verify_param` của request `/api/v2/chat/completions`.

## Điểm yếu mình thử exploit

### Replay InitCaptchaV3 — ĐƯỢC

Verbatim replay request gốc → server trả `certifyId` mới. Có thể spam Init không giới hạn.

```python
# experiments/level1_replay.py — Test 1: PASS
{"CertifyId": "CWvP3XMUUD", "Code": "Success", "CaptchaType": "TRACELESS"}
```

→ Init không có anti-replay. Logical: Init không cấp `securityToken`, chỉ alloc id.

### Sign request mới — KHÔNG ĐƯỢC

Mình thử sign request mới với `AccessKeyId` public + đoán secret:
- Empty secret → 401
- AccessKeyId làm secret → 401
- "captcha" làm secret → 401

```
Code: 401, Message: "Specified signature is not matched with our calculation!"
```

→ AccessKeySecret là **server-side**, không có trong JS frontend. Z.ai backend tự sign trước khi forward request lên Aliyun (hoặc proxy qua endpoint của họ).

### Replay VerifyCaptchaV3 — KHÔNG ĐƯỢC

Replay verbatim với `certifyId` đã consume:
```
{"VerifyResult": false, "VerifyCode": "F014", "certifyId": "6URT4AZe2q"}
```

→ `certifyId` là **one-shot**. Đã verify thành công 1 lần là chết.

### Replay full `captcha_verify_param` cho /chat — KHÔNG ĐƯỢC

Server check `certifyId` đã consume → trả:
```json
{
  "captcha_error_type": "verify_failed",
  "code": "FRONTEND_CAPTCHA_REQUIRED",
  "verify_code": "F018"
}
```

## Decode `captcha_verify_param`

Base64 → JSON:
```json
{
  "sceneId": "didk33e0",
  "certifyId": "MfZGyBGGbA",
  "isSign": true,
  "securityToken": "6oOo7e72nA61uVLiZVKi..."
}
```

`securityToken` là token z.ai backend dùng để verify với Aliyun (không phải để verify giữa browser ↔ z.ai).

## Decode `DeviceToken`

`DeviceToken` (truyền lên Init) base64 decode ra pattern:
```
SG_WEB#<32 hex>-h-<timestamp_ms>-<32 hex>#<encrypted_payload>#<int>#<32 hex>
```

`encrypted_payload` ở giữa là phần khóa — chứa fingerprint đã AES encrypt. Reverse tầng này = reverse Aliyun Captcha SDK = công việc 2-6 tháng full-time.

## Tại sao Playwright là lựa chọn duy nhất

Để có `captcha_verify_param` valid, phải:
1. Chạy được Aliyun JS thật (vì nó tạo deviceToken từ runtime fingerprint)
2. Gọi Init → Verify với data hợp lệ
3. Z.ai backend sign request hộ → cần qua frontend z.ai

Cả 3 đều cần browser engine + page chat.z.ai. → Playwright headless Chromium là cách rẻ nhất.

## Cấu trúc trong server

`src/zai_server.py` không tự gọi Aliyun — nó để Playwright open `chat.z.ai` page, hook `window.fetch` để tee response stream của `/api/v2/chat/completions`. Frontend tự lo captcha. Server chỉ:
- Inject prompt vào `#chat-input`
- Press Enter
- Đọc SSE stream qua hook
- Translate sang format OpenAI / Anthropic

## Bài học

1. **Bảo mật theo lớp**: signature dễ crack (5 phút), captcha khó crack (tháng). Z.ai biết signature sẽ leak nên không phụ thuộc vào nó.

2. **Anti-replay khác anti-forge**: Init không cần anti-replay vì không cấp gì giá trị. Verify cần cả hai vì cấp `securityToken`.

3. **Captcha V3 silent**: không có UI, hoàn toàn dựa vào fingerprint + behavior trace. User experience tốt nhưng vẫn rất khó bypass.

4. **Khi nào nên reverse, khi nào nên dùng browser**: nếu thuật toán có hằng số stable (như HMAC SECRET), reverse được. Nếu dựa vào runtime fingerprint + server-side signing, browser thật là cách duy nhất.
