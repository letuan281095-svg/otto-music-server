---
title: Otto Music Server
emoji: 🎵
colorFrom: blue
colorTo: cyan
sdk: docker
app_port: 5005
---

# Otto Robot — Music Server (100% NhacCuaTui)

Server tìm kiếm và stream nhạc MP3 chuẩn endpoint `/stream_pcm` cho **Otto Robot / Xiaozhi ESP32**, sử dụng **duy nhất nguồn NhacCuaTui (`nhaccuatui.com`)**:

- **100% NhacCuaTui**: Đã loại bỏ hoàn toàn Zing MP3, SoundCloud và YouTube.
- **Ưu tiên chuẩn tên ca sĩ**: Khi yêu cầu *tên bài hát + tên ca sĩ* (hoặc nói câu tự nhiên như *"Diễm xưa của Khánh Ly"*, *"Diễm xưa - Đàm Vĩnh Hưng"*), thuật toán chấm điểm trên tập 30 kết quả bài hát để chọn đúng phiên bản của ca sĩ đó, đồng thời loại bỏ karaoke/beat/remix nếu không yêu cầu.
- **Hỗ trợ lời bài hát Karaoke (`.lrc`)**: Tự động giải mã RC4 `timedLyric` từ NhacCuaTui sang chuẩn LRC cho màn hình ESP32 (`/lyric/nct_<key>.lrc`).
- **Stream MP3 128kbps sạch cho ESP32**: Chuẩn hóa qua `ffmpeg` để loại bỏ ảnh bìa ID3 nặng, phát nhanh và không tốn RAM trên mạch.
