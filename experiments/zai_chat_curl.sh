#!/bin/bash
# Minimal reproduction of the chat.z.ai /api/v2/chat/completions call
# Generated from browser capture + cleaned up.
#
# IMPORTANT:
# - All tokens below are from 2026-06-14 capture → they are expired.
# - captcha_verify_param is single-use and tied to a specific CAPTCHA solve.
# - x-signature is likely request-specific (body hash + ts + secret).
#
# To experiment:
#   1. Open https://chat.z.ai in browser (logged in)
#   2. Open DevTools → Network → fetch the completions request after sending a message
#   3. "Copy as cURL" → replace the values here
#   4. Run: bash zai_chat_curl.sh "your message here"

MESSAGE=${1:-"do you know code"}

curl 'https://chat.z.ai/api/v2/chat/completions' \
  -H 'accept: */*' \
  -H 'accept-language: en-US' \
  -H 'authorization: Bearer eyJhbGciOiJFUzI1NiIsInR5cCI6IkpXVCJ9.eyJpZCI6ImIzMzZhZTQ0LWY1MmEtNDg2Yy05NzU5LWIzN2E5NjU1NDM5NyIsImVtYWlsIjoibWhpZXVwaGFtMUBnbWFpbC5jb20ifQ.4uUpdMB7Go-olCsSoL6vKmAfp-O6wLg5_ljA7ooHvfilpAVUBsvXBtnY_kmz9E6SiPdqQUBW8Ur-B7CVaIJ9Rw' \
  -H 'content-type: application/json' \
  -H 'origin: https://chat.z.ai' \
  -H 'sec-ch-ua: "Chromium";v="148", "Google Chrome";v="148", "Not/A)Brand";v="99"' \
  -H 'sec-ch-ua-mobile: ?0' \
  -H 'sec-ch-ua-platform: "macOS"' \
  -H 'sec-fetch-dest: empty' \
  -H 'sec-fetch-mode: cors' \
  -H 'sec-fetch-site: same-origin' \
  -H 'user-agent: Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36' \
  -H 'x-fe-version: prod-fe-1.1.46' \
  -H 'x-region: overseas' \
  -H 'x-signature: 2837a1dc38b6738c3392571651176a8059f2901ddfd017950a87bb70952b4866' \
  --data-raw '{
    "stream": true,
    "model": "GLM-5.1",
    "messages": [{"role": "user", "content": "'"$MESSAGE"'"}],
    "signature_prompt": "'"$MESSAGE"'",
    "params": {},
    "extra": {},
    "features": {
      "image_generation": false,
      "web_search": false,
      "auto_web_search": false,
      "preview_mode": true,
      "flags": [],
      "vlm_tools_enable": false,
      "vlm_web_search_enable": false,
      "vlm_website_mode": false,
      "enable_thinking": true
    },
    "variables": {
      "{{USER_NAME}}": "Test User",
      "{{USER_LOCATION}}": "Unknown",
      "{{CURRENT_DATETIME}}": "2026-06-14 15:00:00",
      "{{CURRENT_DATE}}": "2026-06-14",
      "{{CURRENT_TIME}}": "15:00:00",
      "{{CURRENT_WEEKDAY}}": "Sunday",
      "{{CURRENT_TIMEZONE}}": "Asia/Saigon",
      "{{USER_LANGUAGE}}": "en-US"
    },
    "chat_id": "129ae4eb-adad-4224-a65a-388f4197ebcf",
    "id": "'$(uuidgen | tr "[:upper:]" "[:lower:]")'",
    "current_user_message_id": "'$(uuidgen | tr "[:upper:]" "[:lower:]")'",
    "current_user_message_parent_id": "'$(uuidgen | tr "[:upper:]" "[:lower:]")'",
    "background_tasks": {"title_generation": true, "tags_generation": true},
    "captcha_verify_param": "eyJjZXJ0aWZ5SWQiOiJmckxhUWQ3Tk11Iiwic2NlbmVJZCI6ImRpZGszM2UwIiwiaXNTaWduIjp0cnVlLCJzZWN1cml0eVRva2VuIjoiNm9PbzdlNzJuQTYxdVZMaVpWS2lMWXFGMW05ck9ubzN2RUlQSkthTDdLTHhDSnFiMVVCd1JwbDRwN0VjRlRnZHI4Nm85cGZkbjkzMkxvMGMwZlBQRTlqUGNxYWZscWJRTFpRZFgycllkLzhiaG5xaElwQzdTblJsSXhHUHNxdlgifQ=="
  }' \
  --no-buffer
