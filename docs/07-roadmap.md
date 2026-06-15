# Roadmap

Các hướng có thể làm tiếp, sắp xếp theo độ ưu tiên.

## Sắp tới

### Image / multimodal input
Z.ai có VLM (GLM-4.5V). Cần reverse:
- Endpoint upload file (drag ảnh vào chat capture request)
- Format `messages` khi có image reference
- Map sang OpenAI multimodal `image_url` format

### Tự refresh JWT
Hiện tại phải copy thủ công khi token hết hạn. Có thể script Playwright login Google OAuth tự động rồi extract `token` cookie.

### Browser pool
Hiện tại 1 browser → 1 request tại 1 thời điểm (asyncio.Lock). Có thể launch N contexts song song để serve nhiều request đồng thời.

### Skip warm reload
Mỗi request `_warm()` reload page → mất 5s. Có thể navigate về `chat.z.ai/` chỉ khi cần (sau lỗi). Trade-off: state cũ có thể leak sang turn mới.

## Khám phá

### Reverse engineer Aliyun Captcha V3
Mục tiêu nghiên cứu thuần tuý:
- Decode `wl()` obfuscator của `index-Bk-czBCh.js` (đã có array `r`, chỉ cần implement RC4)
- Deobfuscate `pe.099.js` của Aliyun bằng `webcrack` / `synchrony`
- Tìm hàm tạo `deviceToken` (canvas + WebGL fingerprint)
- Tìm hàm encrypt `data` cho VerifyCaptchaV3

Khả năng thành công: thấp. Aliyun có VM-based obfuscation. Đây là project tháng, không phải tuần.

### Multi-account rotation
Run nhiều account song, round-robin để tránh rate limit. Cần:
- Account pool config
- Cookie store cho từng account
- Logic chọn account ít rate limit nhất

### Cache deviceToken
`deviceToken` reusable trong vài giờ (đã verified ở Level 1 replay). Có thể:
- Chạy Playwright 1 lần extract `deviceToken`
- Cache → dùng cho `InitCaptchaV3` thuần Python (skip Playwright cho Init)
- Chỉ cần Playwright cho VerifyCaptchaV3 (cần real browser timing)

→ Giảm overhead còn ~2-3s/request.

## Không làm

### Native tool calling từ z.ai
Đã verified: web UI chỉ cho pick từ whitelist `mcp_servers` server-managed (web_search, deep_research, web_dev...), không nhận custom tool schema. Tool calling qua prompt injection (đang làm) là cách duy nhất.

### Bỏ Playwright hoàn toàn
Cần real browser cho captcha. Trừ khi crack được Aliyun Captcha V3 (xem trên).

### Public deploy
ToS z.ai cấm dùng web UI làm backend cho tool khác. Self-host cá nhân OK, public service rủi ro pháp lý + bị ban account nhanh.
