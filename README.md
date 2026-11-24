---
title: Otto Music Server
emoji: 🎵
colorFrom: blue
colorTo: indigo
sdk: docker
app_port: 7860
---

# Otto Robot — YouTube Music Server (Xiaozhi ESP32)

Server trung gian tìm kiếm và stream nhạc YouTube sang MP3 chuẩn endpoint `/stream_pcm` cho **Otto Robot / Xiaozhi ESP32**.

## Cách sử dụng trên Otto Robot
1. Sau khi Space chạy (`Running`), lấy link dạng:
   `https://<username>-<space-name>.hf.space`
   *(Lưu ý: **không** có dấu `/` ở cuối)*
2. Mở thử link trên trình duyệt để test tìm bài và nghe thử.
3. Vào trang cấu hình WiFi của Otto Robot → dán link trên vào mục **Music URL** → Lưu lại.

## Nếu YouTube báo chặn bot (Sign in to confirm you're not a bot)
Vào **Settings → Variables and secrets → New secret** của Hugging Face Space:
- **Name:** `YOUTUBE_COOKIES`
- **Value:** Dán toàn bộ nội dung file `cookies.txt` (xuất từ trình duyệt bằng extension *Get cookies.txt LOCALLY* với tài khoản Google phụ).
- Space sẽ tự khởi động lại và dùng cookies đó.
