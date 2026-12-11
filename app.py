import gzip
import json
import logging
import re
import subprocess
import time
import unicodedata
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, PlainTextResponse, StreamingResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("otto-music")

app = FastAPI(title="Otto Music Server (NhacCuaTui Exclusive)")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

START_TIME = time.time()

NCT_WEB_URL = "https://www.nhaccuatui.com"
NCT_GRAPH_URL = "https://graph.nhaccuatui.com"
NCT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# Cache: track_id (nct_<key>) -> (stream_url, http_headers, song_key, expires_at)
STREAM_CACHE: Dict[str, Tuple[str, dict, str, float]] = {}
# Cache: song_key -> (lrc_content, expires_at)
LYRIC_CACHE: Dict[str, Tuple[str, float]] = {}
STREAM_CACHE_TTL = 1800  # 30 phút


# =====================================================================
#  Chuẩn hóa tiếng Việt & tách tên bài hát + ca sĩ thông minh
# =====================================================================

def normalize_vn(text: str) -> str:
    """Bỏ dấu tiếng Việt, chuyển chữ thường, chỉ giữ chữ/số và khoảng trắng đơn."""
    if not text:
        return ""
    s = text.strip().lower()
    s = s.replace("đ", "d").replace("Đ", "d")
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = re.sub(r"[^a-z0-9\s]+", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def parse_song_and_artist(song: str, artist: str) -> Tuple[str, str]:
    """
    Tách tên bài hát và tên ca sĩ nếu người dùng/AI đọc gộp vào `song`.
    Ví dụ:
      - song="Diễm xưa của Khánh Ly", artist="" -> ("Diễm xưa", "Khánh Ly")
      - song="Nơi này có anh ca sĩ Sơn Tùng", artist="" -> ("Nơi này có anh", "Sơn Tùng")
      - song="Cắt đôi nỗi sầu - Tăng Duy Tân", artist="" -> ("Cắt đôi nỗi sầu", "Tăng Duy Tân")
    """
    s = (song or "").strip()
    a = (artist or "").strip()
    if not s or a:
        return s, a

    patterns = [
        r"^(.+?)\s+(?:của|cua)\s+(?:ca\s+sĩ\s+|ca\s+si\s+)?(.+)$",
        r"^(.+?)\s+(?:do|bởi|boi)\s+(?:ca\s+sĩ\s+|ca\s+si\s+)?(.+?)(?:\s+(?:hát|hat|thể\s+hiện|the\s+hien|trình\s+bày|trinh\s+bay))?$",
        r"^(.+?)\s+(?:ca\s+sĩ|ca\s+si)\s+(.+)$",
        r"^(.+?)\s+[-–—|]\s+(.+)$",
    ]
    for pat in patterns:
        m = re.match(pat, s, flags=re.IGNORECASE)
        if m:
            cand_song = m.group(1).strip(" -–—\"'")
            cand_artist = m.group(2).strip(" -–—\"'")
            if len(cand_song) >= 2 and len(cand_artist) >= 2:
                return cand_song, cand_artist

    return s, a


def score_nct_track(
    cand_title: str,
    cand_artist: str,
    target_song: str,
    target_artist: str,
    viewed: int = 0,
    rank_index: int = 0,
) -> float:
    """
    Chấm điểm bài hát NhacCuaTui:
    - Bắt buộc khớp tên bài hát.
    - Khi có `target_artist`, ưu tiên tuyệt đối bài hát có tên ca sĩ khớp với `target_artist`.
    - Ưu tiên bản gốc hơn bản karaoke / beat / instrumental / remix (trừ khi người dùng yêu cầu).
    """
    norm_title = normalize_vn(cand_title)
    norm_artist = normalize_vn(cand_artist)
    norm_combined = f"{norm_title} {norm_artist}".strip()

    norm_song = normalize_vn(target_song)
    norm_target_artist = normalize_vn(target_artist)

    score = 0.0

    # 1. Điểm khớp tên bài hát (bắt buộc phải đúng bài)
    if norm_song:
        if norm_title == norm_song:
            score += 150.0
        elif norm_title.startswith(norm_song):
            score += 125.0
        elif norm_song in norm_title:
            score += 100.0
        else:
            song_tokens = [t for t in norm_song.split() if len(t) > 1]
            if song_tokens:
                title_words = set(norm_title.split())
                matched = sum(1 for t in song_tokens if t in title_words)
                ratio = matched / len(song_tokens)
                if ratio >= 0.5:
                    score += 85.0 * ratio
                else:
                    return -999.0
            else:
                return -999.0

    # 2. Điểm khớp tên ca sĩ (ưu tiên cao nhất khi người dùng nói kèm tên ca sĩ)
    if norm_target_artist:
        raw_singers = re.split(r"[,/&]|\b(?:ft|feat|va|voi|cung)\b", cand_artist, flags=re.IGNORECASE)
        norm_singers = [normalize_vn(sg) for sg in raw_singers if normalize_vn(sg)]
        artist_tokens = [t for t in norm_target_artist.split() if len(t) > 1]

        exact_singer_match = any(sg == norm_target_artist for sg in norm_singers)
        prefix_singer_match = any(
            sg.startswith(norm_target_artist + " ") or norm_target_artist.startswith(sg + " ")
            for sg in norm_singers
            if len(sg) >= 4
        )
        tokens_singer_match = bool(artist_tokens) and any(
            all(t in sg.split() for t in artist_tokens) and sg.split()[0] == artist_tokens[0]
            for sg in norm_singers
        )

        if exact_singer_match:
            score += 320.0
        elif prefix_singer_match:
            score += 295.0
        elif tokens_singer_match:
            score += 265.0
        elif norm_target_artist in norm_title:
            score += 220.0
        else:
            # Khác ca sĩ người dùng yêu cầu -> trừ điểm rất nặng để chỉ chọn khi trên NCT không có bản của ca sĩ đó
            score -= 220.0

    # 3. Trừ điểm bản karaoke / beat / mashup / remix nếu người dùng không yêu cầu
    heavy_penalties = ["karaoke", "beat", "instrumental", "nhac song", "mash up", "mashup", "interlude", "che "]
    light_penalties = ["remix", "dj ", "lofi", "slowed", "cover", "chinese ver"]
    for kw in heavy_penalties:
        if kw in norm_combined and kw not in norm_song and kw not in norm_target_artist:
            score -= 55.0
    for kw in light_penalties:
        if kw in norm_combined and kw not in norm_song and kw not in norm_target_artist:
            score -= 22.0

    # 4. Điểm cộng nhẹ cho bài nhiều lượt nghe chính thống & thứ tự tìm kiếm
    if viewed > 0:
        score += min(10.0, len(str(viewed)) * 1.2)
    score -= rank_index * 1.0
    return score


# =====================================================================
#  Giao tiếp trực tiếp REST API JSON `graph.nhaccuatui.com`
#  (Không bị GeoIP redirect trên server Cloud US/Singapore của Render!)
# =====================================================================

def _nct_headers(is_json_post: bool = False) -> Dict[str, str]:
    h = {
        "User-Agent": NCT_USER_AGENT,
        "Accept": "application/json, text/plain, */*",
        "Accept-Encoding": "gzip",
        "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8",
        "Origin": NCT_WEB_URL,
        "Referer": f"{NCT_WEB_URL}/",
        # Spoof VN forwarded IP header so NCT API always serves full Vietnamese catalog on overseas cloud IPs
        "X-Forwarded-For": "14.161.22.108",
    }
    if is_json_post:
        h["Content-Type"] = "application/json"
    return h


def _http_request_bytes(url: str, method: str = "GET", json_body: Optional[dict] = None, timeout: int = 12) -> bytes:
    data_bytes = json.dumps(json_body).encode("utf-8") if json_body is not None else None
    req = urllib.request.Request(
        url,
        data=data_bytes,
        method=method,
        headers=_nct_headers(is_json_post=(json_body is not None)),
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return raw


def _rc4_decrypt(key: bytes, encrypted: bytes) -> bytes:
    S = list(range(256))
    j = 0
    key_len = len(key)
    for i in range(256):
        j = (j + S[i] + key[i % key_len]) % 256
        S[i], S[j] = S[j], S[i]
    i = 0
    j = 0
    out = bytearray(len(encrypted))
    for idx, byte in enumerate(encrypted):
        i = (i + 1) % 256
        j = (j + S[i]) % 256
        S[i], S[j] = S[j], S[i]
        out[idx] = byte ^ S[(S[i] + S[j]) % 256]
    return bytes(out)


def _nct_search_candidates(query: str, pagesize: int = 30) -> List[dict]:
    """Gọi trực tiếp API `/api/v1/search/song` của `graph.nhaccuatui.com`."""
    encoded_kw = urllib.parse.quote(query)
    url = f"{NCT_GRAPH_URL}/api/v1/search/song?keyword={encoded_kw}&pageindex=1&pagesize={pagesize}&correct=false"
    payload = {
        "keyword": encoded_kw,
        "pageindex": 1,
        "pagesize": pagesize,
        "isShowLoading": False,
    }
    raw = _http_request_bytes(url, method="POST", json_body=payload, timeout=12)
    res = json.loads(raw.decode("utf-8", errors="ignore"))
    songs: List[dict] = []
    if res.get("code") == 0:
        data = res.get("data") or {}
        if isinstance(data, dict):
            raw_songs = data.get("songs") or []
            if isinstance(raw_songs, list):
                songs.extend(s for s in raw_songs if isinstance(s, dict) and s.get("key"))

    # Dự phòng thêm `/api/v3/search/all` nếu `correct=false` chưa khớp từ khóa gõ sai chính tả
    if not songs:
        url_all = f"{NCT_GRAPH_URL}/api/v3/search/all?keyword={encoded_kw}&correct=true"
        raw_all = _http_request_bytes(
            url_all,
            method="POST",
            json_body={"keyword": query, "isShowLoading": False},
            timeout=12,
        )
        res_all = json.loads(raw_all.decode("utf-8", errors="ignore"))
        if res_all.get("code") == 0:
            adata = res_all.get("data") or {}
            if isinstance(adata, dict):
                for s in adata.get("songs") or []:
                    if isinstance(s, dict) and s.get("key"):
                        songs.append(s)

    return songs


def _nct_get_song_detail(song_key: str) -> Optional[dict]:
    """Gọi trực tiếp `/api/v1/song/detail/{key}` trên `graph.nhaccuatui.com`."""
    url = f"{NCT_GRAPH_URL}/api/v1/song/detail/{urllib.parse.quote(song_key)}"
    raw = _http_request_bytes(url, method="GET", timeout=10)
    res = json.loads(raw.decode("utf-8", errors="ignore"))
    if res.get("code") == 0 and isinstance(res.get("data"), dict):
        return res["data"]
    return None


def _nct_pick_stream_url(detail: dict) -> Optional[str]:
    """Chọn link MP3 trực tiếp từ `streamURL` (ưu tiên 128kbps nhẹ cho ESP32, sau đó 320kbps miễn phí)."""
    streams = detail.get("streamURL") or []
    if not isinstance(streams, list):
        return None

    free_streams: List[Tuple[int, str]] = []
    for item in streams:
        if not isinstance(item, dict):
            continue
        if item.get("onlyVIP") is True:
            continue
        url = item.get("stream") or item.get("download") or ""
        if not isinstance(url, str) or not url.startswith("http"):
            continue
        q_type = str(item.get("type") or "")
        priority = 0 if q_type == "128" else (1 if q_type == "320" else 2)
        free_streams.append((priority, url))

    if not free_streams:
        return None

    free_streams.sort(key=lambda x: x[0])
    return free_streams[0][1]


def _nct_fetch_and_cache_lyric(song_key: str) -> Optional[str]:
    """Gọi `/api/v1/song/lyric/detail?songKey=...` và giải mã RC4 `timedLyric` sang `.lrc`."""
    now = time.time()
    cached = LYRIC_CACHE.get(song_key)
    if cached and cached[1] > now:
        return cached[0]

    try:
        url = f"{NCT_GRAPH_URL}/api/v1/song/lyric/detail?songKey={urllib.parse.quote(song_key)}"
        raw = _http_request_bytes(url, method="GET", timeout=8)
        res = json.loads(raw.decode("utf-8", errors="ignore"))
        if res.get("code") != 0 or not isinstance(res.get("data"), dict):
            return None

        ldata = res["data"]
        timed_url = ldata.get("timedLyric")
        decrypt_key = (ldata.get("keyDecryptLyric") or "Lyr1cjust4nct").encode("utf-8")

        if isinstance(timed_url, str) and timed_url.startswith("http"):
            lrc_raw = _http_request_bytes(timed_url, method="GET", timeout=8).decode("ascii", errors="ignore").strip()
            if lrc_raw:
                if lrc_raw.startswith("["):
                    LYRIC_CACHE[song_key] = (lrc_raw, now + STREAM_CACHE_TTL)
                    return lrc_raw
                enc_bytes = bytes.fromhex(lrc_raw)
                dec_bytes = _rc4_decrypt(decrypt_key, enc_bytes)
                lrc_text = dec_bytes.decode("utf-8", errors="ignore").strip()
                if "[" in lrc_text and "]" in lrc_text:
                    LYRIC_CACHE[song_key] = (lrc_text, now + STREAM_CACHE_TTL)
                    return lrc_text
    except Exception as e:
        logger.debug("Không tải/giải mã được lyric NCT cho %s: %s", song_key, e)

    return None


def search_nhaccuatui(song: str, artist: str = "") -> Optional[dict]:
    """
    Tìm bài hát DUY NHẤT trên NhacCuaTui (`graph.nhaccuatui.com`).
    Khi có `artist`, gộp kết quả tìm theo "bài hát + ca sĩ" và tìm theo "bài hát" (tới 60 bài),
    sau đó chấm điểm ưu tiên cao nhất cho bài khớp chính xác tên ca sĩ.
    """
    full_query = f"{song} {artist}".strip()
    logger.info("Searching NhacCuaTui Graph API: song='%s', artist='%s' (query='%s')", song, artist, full_query)

    candidates: List[dict] = []
    seen_keys = set()

    try:
        for item in _nct_search_candidates(full_query, pagesize=30):
            k = item.get("key")
            if k and k not in seen_keys:
                seen_keys.add(k)
                candidates.append(item)
    except Exception as e:
        logger.warning("NCT Graph search error for '%s': %s", full_query, e)

    if artist:
        try:
            for item in _nct_search_candidates(song, pagesize=30):
                k = item.get("key")
                if k and k not in seen_keys:
                    seen_keys.add(k)
                    candidates.append(item)
        except Exception as e:
            logger.debug("NCT secondary song search error for '%s': %s", song, e)

    if not candidates:
        return None

    scored: List[Tuple[float, dict]] = []
    for idx, item in enumerate(candidates):
        if item.get("statusPlay", 1) == 0:
            continue
        s_title = item.get("name") or ""
        s_artist = item.get("artistName") or ""
        viewed = int(item.get("viewed") or 0)
        sc = score_nct_track(s_title, s_artist, song, artist, viewed=viewed, rank_index=idx)
        if sc > -500.0:
            scored.append((sc, item))

    if not scored:
        return None

    scored.sort(key=lambda x: x[0], reverse=True)

    # Duyệt tối đa 5 ứng viên điểm cao nhất để lấy link stream MP3 thực tế
    for sc, chosen in scored[:5]:
        song_key = chosen["key"]
        try:
            detail = _nct_get_song_detail(song_key)
        except Exception as e:
            logger.warning("NCT detail error for %s: %s", song_key, e)
            continue

        if not detail:
            continue

        stream_url = _nct_pick_stream_url(detail)
        if not stream_url:
            logger.info(
                "NCT song %s (%s - %s) has no free stream (VIP?), trying next...",
                song_key, chosen.get("name"), chosen.get("artistName"),
            )
            continue

        track_id = f"nct_{song_key}"
        headers = {
            "User-Agent": NCT_USER_AGENT,
            "Referer": f"{NCT_WEB_URL}/",
        }
        STREAM_CACHE[track_id] = (stream_url, headers, song_key, time.time() + STREAM_CACHE_TTL)

        # Kiểm tra nhanh lyric LRC
        has_lrc = _nct_fetch_and_cache_lyric(song_key) is not None
        lyric_url = f"/lyric/{track_id}.lrc" if has_lrc else ""

        title_out = detail.get("name") or chosen.get("name") or song
        artist_out = detail.get("artistName") or chosen.get("artistName") or artist or "NhacCuaTui"
        dur_out = int(detail.get("duration") or chosen.get("duration") or 0)

        logger.info(
            "Selected NhacCuaTui [score=%.1f]: %s - %s (key=%s, lrc=%s)",
            sc, title_out, artist_out, song_key, has_lrc,
        )
        return {
            "track_id": track_id,
            "title": title_out,
            "artist": artist_out,
            "duration": dur_out,
            "lyric_url": lyric_url,
            "source": "nhaccuatui",
        }

    return None


def resolve_stream_for_play(track_id: str) -> Tuple[str, dict]:
    now = time.time()
    cached = STREAM_CACHE.get(track_id)
    if cached and cached[3] > now:
        return cached[0], cached[1]

    if not track_id.startswith("nct_"):
        raise HTTPException(status_code=404, detail=f"Chỉ hỗ trợ nguồn NhacCuaTui (track_id={track_id})")

    song_key = track_id[4:]
    detail = _nct_get_song_detail(song_key)
    if not detail:
        raise HTTPException(status_code=404, detail="Không tìm thấy bài hát trên NhacCuaTui")

    stream_url = _nct_pick_stream_url(detail)
    if not stream_url:
        raise HTTPException(status_code=404, detail="Bài hát này không có stream miễn phí trên NhacCuaTui")

    headers = {
        "User-Agent": NCT_USER_AGENT,
        "Referer": f"{NCT_WEB_URL}/",
    }
    STREAM_CACHE[track_id] = (stream_url, headers, song_key, time.time() + STREAM_CACHE_TTL)
    return stream_url, headers


# =====================================================================
#  HTTP Endpoints cho ESP32 Otto Robot / Xiaozhi
# =====================================================================

@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": "Otto Music Server (NhacCuaTui Graph API)",
        "sources": ["nhaccuatui"],
        "uptime": int(time.time() - START_TIME),
        "cached_tracks": len(STREAM_CACHE),
    }


@app.get("/stream_pcm")
@app.get("//stream_pcm")
def stream_pcm(
    song: str = Query(..., description="Tên bài hát"),
    artist: str = Query("", description="Tên ca sĩ (tùy chọn)"),
):
    parsed_song, parsed_artist = parse_song_and_artist(song, artist)
    if not parsed_song:
        raise HTTPException(status_code=400, detail="Missing 'song' parameter")

    result = search_nhaccuatui(parsed_song, parsed_artist)
    if not result:
        q_disp = f"{parsed_song} - {parsed_artist}" if parsed_artist else parsed_song
        raise HTTPException(status_code=404, detail=f"Không tìm thấy bài hát '{q_disp}' trên NhacCuaTui")

    resp = {
        "title": result["title"],
        "artist": result["artist"],
        "audio_url": f"/play/{result['track_id']}.mp3",
        "duration": result["duration"],
        "source": "nhaccuatui",
    }
    if result.get("lyric_url"):
        resp["lyric_url"] = result["lyric_url"]
    return resp


@app.get("/lyric/{track_id}.lrc", response_class=PlainTextResponse)
def get_lyric(track_id: str):
    if not track_id.startswith("nct_"):
        raise HTTPException(status_code=404, detail="Unsupported track_id")
    song_key = track_id[4:]
    lrc = _nct_fetch_and_cache_lyric(song_key)
    if not lrc:
        raise HTTPException(status_code=404, detail="No LRC lyric available")
    return PlainTextResponse(content=lrc, media_type="text/plain; charset=utf-8")


@app.get("/play/{track_id}.mp3")
def play_mp3(track_id: str):
    try:
        stream_url, http_headers = resolve_stream_for_play(track_id)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to resolve NCT stream for %s: %s", track_id, e)
        raise HTTPException(status_code=500, detail=f"Failed to fetch audio: {e}")

    ffmpeg_cmd = [
        "ffmpeg",
        "-reconnect", "1",
        "-reconnect_streamed", "1",
        "-reconnect_delay_max", "5",
    ]
    if http_headers:
        header_str = "".join(f"{k}: {v}\r\n" for k, v in http_headers.items())
        ffmpeg_cmd += ["-headers", header_str]

    ffmpeg_cmd += [
        "-i", stream_url,
        "-vn",
        "-map_metadata", "-1",
        "-f", "mp3",
        "-ab", "128k",
        "-ar", "44100",
        "-ac", "2",
        "-write_xing", "0",
        "-id3v2_version", "0",
        "-loglevel", "error",
        "pipe:1",
    ]

    def generate():
        proc = subprocess.Popen(
            ffmpeg_cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=16384,
        )
        try:
            while True:
                chunk = proc.stdout.read(8192)
                if not chunk:
                    break
                yield chunk
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
            if proc.stderr:
                err = proc.stderr.read().decode("utf-8", errors="ignore").strip()
                if err:
                    logger.warning("ffmpeg stderr (%s): %s", track_id, err)
                proc.stderr.close()
            if proc.stdout:
                proc.stdout.close()

    return StreamingResponse(
        generate(),
        media_type="audio/mpeg",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        },
    )


@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
def index():
    return """<!DOCTYPE html>
<html lang="vi">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Otto Music Server — NhacCuaTui</title>
  <style>
    body { font-family: system-ui, sans-serif; background: #0f172a; color: #e2e8f0; max-width: 640px; margin: 40px auto; padding: 0 16px; }
    .card { background: #1e293b; padding: 20px; border-radius: 12px; }
    input { width: 100%; padding: 10px; margin: 8px 0; border-radius: 8px; border: 1px solid #334155; background: #0f172a; color: #fff; box-sizing: border-box; }
    button { padding: 10px 18px; border: none; border-radius: 8px; background: #0ea5e9; color: #fff; font-weight: 600; cursor: pointer; }
    button:hover { background: #0284c7; }
    pre { background: #0f172a; padding: 12px; border-radius: 8px; overflow-x: auto; font-size: 13px; }
    audio { width: 100%; margin-top: 12px; }
  </style>
</head>
<body>
  <div class="card">
    <h2>🎵 Otto Music Server (NhacCuaTui Graph API)</h2>
    <p>Stream nhạc trực tiếp 100% từ <b>NhacCuaTui (graph.nhaccuatui.com)</b> — ưu tiên đúng tên ca sĩ & hỗ trợ lời bài hát LRC:</p>
    <input id="song" placeholder="Tên bài hát (vd: Diễm Xưa)" value="Diễm Xưa" />
    <input id="artist" placeholder="Ca sĩ (tùy chọn, vd: Khánh Ly)" value="Khánh Ly" />
    <button onclick="testSong()">Tìm & Phát thử</button>
    <pre id="out">Sẵn sàng...</pre>
    <audio id="player" controls></audio>
  </div>
  <script>
    async function testSong() {
      const song = document.getElementById('song').value;
      const artist = document.getElementById('artist').value;
      const out = document.getElementById('out');
      const player = document.getElementById('player');
      out.textContent = 'Đang tìm bài hát trên NhacCuaTui...';
      try {
        const res = await fetch('/stream_pcm?song=' + encodeURIComponent(song) + '&artist=' + encodeURIComponent(artist));
        const data = await res.json();
        out.textContent = JSON.stringify(data, null, 2);
        if (data.audio_url) {
          player.src = data.audio_url;
          player.play();
        }
      } catch (e) {
        out.textContent = 'Lỗi: ' + e;
      }
    }
  </script>
</body>
</html>"""
