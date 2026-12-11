---
title: Otto Music Server
emoji: 🎵
colorFrom: purple
colorTo: indigo
sdk: docker
app_port: 5005
---

# Otto Robot — Music Server (Zing MP3 + SoundCloud)

Server tìm kiếm và stream nhạc MP3 chuẩn endpoint `/stream_pcm` cho **Otto Robot / Xiaozhi ESP32**:

1. **Ưu tiên số 1: Zing MP3 (`zingmp3.vn`)** — Tìm kiếm chuẩn bài hát Việt, chấm điểm ưu tiên khớp chính xác **tên bài hát + tên ca sĩ**, tự loại trừ các bản karaoke/beat/remix nếu không yêu cầu, kèm lời bài hát `.lrc` đồng bộ thời gian thực (`/lyric/<track_id>.lrc`).
2. **Ưu tiên số 2 (Dự phòng): SoundCloud** — Tự động chuyển sang tìm đúng bài hát + ca sĩ trên SoundCloud nếu Zing MP3 không có bản của ca sĩ đó hoặc bài bị khóa VIP.
3. **Đã bỏ hoàn toàn YouTube** — Không cần `YOUTUBE_COOKIES`, không cần Deno runtime, container nhẹ và khởi động nhanh trên Render.

## Các Endpoint
- `GET /stream_pcm?song=<tên bài>&artist=<ca sĩ>` — Trả về JSON (`title`, `artist`, `audio_url`, `lyric_url`, `duration`, `source`). Hỗ trợ tự tách câu nói tự nhiên như `"Nơi này có anh của Sơn Tùng"`.
- `GET /play/<track_id>.mp3` — Stream MP3 CBR 128kbps 44.1kHz sạch (đã lọc bỏ ảnh bìa ID3 lớn giúp ESP32 không bị nghẽn RAM).
- `GET /lyric/<track_id>.lrc` — Nội dung lời bài hát chuẩn LRC cho màn hình ESP32.
- `GET /health` — Kiểm tra trạng thái server.
