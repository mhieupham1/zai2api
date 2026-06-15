# Crack `x-signature`

Đây là phần "lõi" của reverse engineering — tự sign được header `x-signature` cho request `/api/v2/chat/completions` mà không cần browser.

## Đầu vào quan sát được

Mỗi request có 3 thứ liên quan đến signature:
- Query string: `signature_timestamp=1781423148007`, `requestId=f42c1811-...`, `user_id=...`
- Body: `signature_prompt: "do you know code"` (= nội dung message)
- Header: `x-signature: 4d0cc49d249a4da960e3af59ce1b177f9b355ca2bc0971cd6f00ed8044d51a9c` (64 hex)

64 hex → SHA-256 hoặc HMAC-SHA256.

## Quy trình tìm hàm signature

### Bước 1: Initiator stack

DevTools → Network → request `/api/v2/chat/completions` → tab Initiator:

```
fetch    @  jquery.min.js:1
hre      @  index-Bk-czBCh.js:63
ts       @  index-Bk-czBCh.js:1160
Ca       @  index-Bk-czBCh.js:1156
Ln       @  index-Bk-czBCh.js:1156
onSubmit @  index-Bk-czBCh.js:1165
```

→ File chính là `index-Bk-czBCh.js` (Vite bundle, ~2.5MB).

### Bước 2: Grep `x-signature`

```bash
grep -n "X-Signature" index-Bk-czBCh.js
```

Tìm được dòng:
```js
"X-FE-Version":"prod-fe-1.1.46","X-Signature":a
```

→ Hàm gọi `hre(t, e, ...)` nhận `a` là signature đã tính sẵn.

### Bước 3: Truy ngược nguồn của `a`

Lùi lên trong cùng function:
```js
const{signature:Gl,timestamp:Hp}=aV(Zt,Mn,kn);
```

→ Hàm `aV(sortedPayload, prompt, timestamp)` trả về `{signature, timestamp}`.

### Bước 4: Đọc `aV` (đã deobfuscate thủ công)

```js
const aV = (t, e, r) => {
  const i = Number(r);
  const c = new TextEncoder().encode(e);     // prompt → bytes
  let d = "";
  for (let k = 0; k < c.length; k += 32768) {
    d += String.fromCharCode.apply(null, Array.from(c.slice(k, k + 32768)));
  }
  const p = btoa(d);                          // base64(prompt UTF-8)
  const h = t + "|" + p + "|" + r;            // message để HMAC
  const v = Math.floor(i / (5 * 60 * 1000));  // window 5 phút
  const m = oS[TEMPLATE_KEY].replace(PLACEHOLDER, "" + v);
  return {
    signature: oS.hmac(m, h).hex(),
    timestamp: r
  };
};
```

`oS` = thư viện js-sha256, `oS.hmac(key, msg).hex()` = HMAC-SHA256 hex.

### Bước 5: Lấy 3 hằng số bị obfuscate

`TEMPLATE_KEY`, `PLACEHOLDER`, `TEMPLATE` đều ẩn trong `oS[wl(...)].replace(wl(...), ...)`. `wl` là RC4 string-array decoder.

**Cách nhanh nhất**: set logpoint trong DevTools, đọc giá trị runtime. Trong console khi đang pause ở breakpoint:

```js
oS[a(n._0xcb444c, "qvEt")]    // → SECRET template
a(348, n._0xb4b73)             // → PLACEHOLDER
a(371, n._0x1ef233)            // → "hmac"
```

Kết quả runtime:
- Template = `"key-@@@@)))()((9))-xxxx&&&%%%%%"` (31 chars)
- Placeholder = không có (z.ai dùng `.replace(PLACEHOLDER, window)` nhưng PLACEHOLDER không có trong template → no-op)
- Method = `hmac`

→ Thực ra đơn giản hơn dự đoán: `key = TEMPLATE` (cố định), KHÔNG xoay theo window.

Đợi đã — kiểm tra lại với log runtime của bạn:
```
inner_key (m) = HMAC_SHA256(SECRET, str(window))
```

Đúng là HAI tầng HMAC: tầng ngoài dùng `m` làm key, `m` được tính từ SECRET + window. Phần `.replace(...)` trong code minify chính là phần substitute window vào template. Dù template không chứa placeholder, `replace` không lỗi → trả về template y nguyên → `oS.hmac(template, "5938089")` thay vì `oS.hmac("key-...replaced...", h)`. Đây là cách obfuscate trá hình.

Công thức cuối:
```
SECRET     = "key-@@@@)))()((9))-xxxx&&&%%%%%"
window     = floor(timestamp_ms / 300_000)
inner_key  = HMAC_SHA256(SECRET, str(window)).hex()
sortedPayload = "requestId,<uuid>,timestamp,<ms>,user_id,<uuid>"
msg        = sortedPayload + "|" + base64_utf8(prompt) + "|" + str(timestamp_ms)
signature  = HMAC_SHA256(inner_key, msg).hex()
```

## Verify

`src/verify_signature.py` chạy 2 capture thật → match 100%:

```
Test 1: prompt='yes i want new skill'
  inner_key = 8221fa63351978fd75aed04ec2fcd57633a712411127f6cad72684cdf153a5be
  signature = e32eb6122894b2a685679efb4db899f47bb2e7135fe7279fc06b0d81fea18f9d ✓

Test 2: prompt='do you know code'
  signature = 4d0cc49d249a4da960e3af59ce1b177f9b355ca2bc0971cd6f00ed8044d51a9c ✓
```

## Bài học

1. **Không tốn công deobfuscate hết** — set logpoint ở runtime nhanh hơn nhiều. RC4 string-array `wl` decode được nhưng cần parse cả file 2.5MB, mất 1 buổi. Logpoint mất 5 phút.

2. **Pattern HMAC-nested-with-time-window** là chuẩn industry để chống replay. Đặc điểm:
   - Time window càng nhỏ càng an toàn nhưng càng dễ lệch giờ → 5 phút là sweet spot
   - Inner key xoay → leak inner key chỉ valid 5 phút
   - Outer message bind vào prompt → cùng inner_key cũng không replay sang prompt khác

3. **Anti-pattern bảo mật**: SECRET hardcode trong JS frontend. Bất cứ ai có thời gian đều extract được. Đây không phải bug, đây là **security through obscurity** — z.ai chấp nhận rằng motivated attackers sẽ crack, lớp này chỉ chặn casual scrapers.

4. **Lớp bảo vệ thật** không phải signature mà là captcha (lớp 3) — vì cần `AccessKeySecret` server-side để forge.
