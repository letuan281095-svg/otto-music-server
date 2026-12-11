import gzip
import hashlib
import hmac
import http.cookiejar
import json
import logging
import re
import subprocess
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple

import yt_dlp
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, PlainTextResponse, StreamingResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("otto-music")

app = FastAPI(title="Otto Music Server (Zing MP3 + SoundCloud)")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

START_TIME = time.time()

# Cache: track_key -> (stream_url, http_headers, webpage_url, expires_at)
STREAM_CACHE: Dict[str, Tuple[str, dict, str, float]] = {}
LYRIC_CACHE: Dict[str, Tuple[str, float]] = {}
STREAM_CACHE_TTL = 1800  # 30 phút

# Cấu hình Zing MP3 API v2
ZING_API_URL = "https://zingmp3.vn"
ZING_API_KEY = "X5BM3w8N7MKozC0B85o4KMlzLZKhV00y"
ZING_SECRET_KEY = b"acOrvUS15XRW2o9JksiK1KgQ6Vbds8ZW"
ZING_VERSION = "1.10.21"
ZING_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

_zing_lock = threading.Lock()
_zing_cookie_jar = http.cookiejar.CookieJar()
_zing_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_zing_cookie_jar))
_zing_cookie_expires_at = 0.0


# =====================================================================
#  Chuẩn hóa tiếng Việt & tách tên bài hát / ca sĩ thông minh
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
    Tách tên bài hát và ca sĩ nếu người dùng/AI gộp chung vào tham số `song`.
    Ví dụ:
      - song="Nơi này có anh của Sơn Tùng", artist="" -> ("Nơi này có anh", "Sơn Tùng")
      - song="Cắt đôi nỗi sầu - Tăng Duy Tân", artist="" -> ("Cắt đôi nỗi sầu", "Tăng Duy Tân")
    """
    s = (song or "").strip()
    a = (artist or "").strip()
    if not s or a:
        return s, a

    # Mẫu: "<tên bài> của (ca sĩ)? <tên ca sĩ>" hoặc "<tên bài> do <ca sĩ> hát/thể hiện"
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


def score_track_match(
    cand_title: str,
    cand_artist: str,
    target_song: str,
    target_artist: str,
    rank_index: int = 0,
) -> float:
    """
    Chấm điểm độ khớp bài hát & ca sĩ.
    Khi người dùng có truyền `target_artist`, ưu tiên rất mạnh cho bài khớp tên ca sĩ.
    """
    norm_title = normalize_vn(cand_title)
    norm_artist = normalize_vn(cand_artist)
    # Với SoundCloud, tên ca sĩ thường nằm ngay trong tiêu đề (vd: "Lạc Trôi - Sơn Tùng M-TP")
    norm_combined = f"{norm_title} {norm_artist}".strip()

    norm_song = normalize_vn(target_song)
    norm_target_artist = normalize_vn(target_artist)

    score = 0.0
    song_match_ratio = 0.0

    # 1. Điểm khớp tên bài hát (BẮT BUỘC phải khớp tên bài hát!)
    if norm_song:
        if norm_title == norm_song:
            score += 140.0
            song_match_ratio = 1.0
        elif norm_title.startswith(norm_song):
            score += 115.0
            song_match_ratio = 1.0
        elif norm_song in norm_title:
            score += 95.0
            song_match_ratio = 0.95
        else:
            song_tokens = [t for t in norm_song.split() if len(t) > 1]
            if song_tokens:
                title_words = set(norm_title.split())
                matched = sum(1 for t in song_tokens if t in title_words)
                song_match_ratio = matched / len(song_tokens)
                if song_match_ratio >= 0.5:
                    score += 80.0 * song_match_ratio
                else:
                    # Bài hát khác hẳn bài người dùng yêu cầu (dù cùng ca sĩ) -> loại bỏ!
                    return -999.0
            else:
                return -999.0

    # 2. Điểm khớp tên ca sĩ (ưu tiên cao nhất khi người dùng nêu tên ca sĩ)
    if norm_target_artist:
        artist_tokens = [t for t in norm_target_artist.split() if len(t) > 1]
        combined_words = set(norm_combined.split())
        if norm_target_artist == norm_artist:
            score += 220.0
        elif norm_target_artist in norm_artist or (norm_artist and norm_artist in norm_target_artist and len(norm_artist) >= 4):
            score += 200.0
        elif artist_tokens and all(t in norm_artist.split() for t in artist_tokens):
            score += 185.0
        elif norm_target_artist in norm_combined or (artist_tokens and all(t in combined_words for t in artist_tokens)):
            score += 155.0
        else:
            # Nếu không khớp đầy đủ cụm tên ca sĩ (ví dụ người dùng yêu cầu "Hà Anh Tuấn" mà bài là "Trần Mạnh Tuấn", chỉ trùng 1 từ "Tuấn")
            # Chỉ chấp nhận khớp một phần khi người dùng nói tên 1 từ hoặc khớp >= 2/3 số từ cho nghệ danh rất dài (>= 4 từ)
            matched_a = sum(1 for t in artist_tokens if t in combined_words)
            ratio_a = (matched_a / len(artist_tokens)) if artist_tokens else 0.0
            if ratio_a >= 0.75:
                score += 130.0 * ratio_a
            else:
                # Khác ca sĩ người dùng chỉ định -> phạt nặng để hệ thống ưu tiên đúng ca sĩ hoặc tìm sang SoundCloud
                score -= 160.0

    # 3. Ưu tiên bản gốc hơn bản karaoke / beat / cover / remix (trừ khi người dùng yêu cầu)
    penalty_keywords = ["karaoke", "beat", "instrumental", "nhac song", "cover", "che "]
    bonus_penalty_keywords = ["remix", "dj ", "lofi", "slowed", "mashup"]
    for kw in penalty_keywords:
        if kw in norm_combined and kw not in norm_song and kw not in norm_target_artist:
            score -= 45.0
    for kw in bonus_penalty_keywords:
        if kw in norm_combined and kw not in norm_song and kw not in norm_target_artist:
            score -= 18.0

    # 4. Giữ chút ưu tiên thứ tự kết quả tìm kiếm gốc của nền tảng khi điểm bằng nhau
    score -= rank_index * 1.5
    return score


# =====================================================================
#  Nguồn 1 (Ưu tiên số 1): Zing MP3 (mp3.zing.vn / zingmp3.vn)
# =====================================================================

def _zing_ensure_cookies(force: bool = False) -> None:
    global _zing_cookie_expires_at
    now = time.time()
    if not force and now < _zing_cookie_expires_at and len(_zing_cookie_jar) > 0:
        return
    with _zing_lock:
        if not force and time.time() < _zing_cookie_expires_at and len(_zing_cookie_jar) > 0:
            return
        req = urllib.request.Request(
            f"{ZING_API_URL}/",
            headers={
                "User-Agent": ZING_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
        )
        with _zing_opener.open(req, timeout=10) as resp:
            resp.read(1024)
        _zing_cookie_expires_at = time.time() + 3600


def _zing_sign(api_path: str, hash_params: Dict[str, str]) -> str:
    sorted_str = "".join(f"{k}={v}" for k, v in sorted(hash_params.items()))
    sha256_hex = hashlib.sha256(sorted_str.encode("utf-8")).hexdigest()
    return hmac.new(ZING_SECRET_KEY, (api_path + sha256_hex).encode("utf-8"), hashlib.sha512).hexdigest()


def _zing_api_get(api_path: str, query_params: Dict[str, str], hash_params: Dict[str, str]) -> dict:
    _zing_ensure_cookies(force=False)
    for attempt in range(2):
        ctime = str(int(time.time()))
        hp = dict(hash_params)
        hp["ctime"] = ctime
        hp["version"] = ZING_VERSION
        sig = _zing_sign(api_path, hp)

        qp = dict(query_params)
        qp.update({
            "ctime": ctime,
            "version": ZING_VERSION,
            "sig": sig,
            "apiKey": ZING_API_KEY,
        })
        url = f"{ZING_API_URL}{api_path}?{urllib.parse.urlencode(qp)}"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": ZING_USER_AGENT,
                "Referer": f"{ZING_API_URL}/",
                "Accept": "application/json, text/plain, */*",
                "Accept-Encoding": "gzip",
            },
        )
        with _zing_opener.open(req, timeout=10) as resp:
            raw = resp.read()
            if raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            data = json.loads(raw.decode("utf-8"))

        # err == -201 thường do hết hạn cookie phiên -> làm mới cookie và thử lại 1 lần
        if data.get("err") == -201 and attempt == 0:
            _zing_ensure_cookies(force=True)
            continue
        return data
    return {}


def _zing_fetch_stream_url(encode_id: str) -> Optional[str]:
    """Lấy link MP3 trực tiếp (ưu tiên 128kbps hoặc 320kbps nếu không bị khóa VIP)."""
    data = _zing_api_get(
        "/api/v2/song/get/streaming",
        query_params={"id": encode_id},
        hash_params={"id": encode_id},
    )
    if data.get("err") != 0:
        logger.warning("Zing get/streaming err=%s msg=%s for %s", data.get("err"), data.get("msg"), encode_id)
        return None
    sdata = data.get("data") or {}
    # Ưu tiên 128kbps (tương thích nhẹ nhất cho bộ giải mã MP3 của ESP32) hoặc 320kbps nếu có URL hợp lệ
    for quality in ("128", "320"):
        url = sdata.get(quality)
        if isinstance(url, str) and url.startswith("http"):
            return url
    return None


def _zing_fetch_lyric_lrc(encode_id: str) -> Optional[str]:
    """Tải nội dung file lời bài hát .lrc từ Zing MP3 (nếu có)."""
    now = time.time()
    cached = LYRIC_CACHE.get(encode_id)
    if cached and cached[1] > now:
        return cached[0]

    try:
        data = _zing_api_get(
            "/api/v2/lyric/get/lyric",
            query_params={"id": encode_id},
            hash_params={"id": encode_id},
        )
        if data.get("err") != 0:
            return None
        ldata = data.get("data") or {}
        lrc_file_url = ldata.get("file")
        if isinstance(lrc_file_url, str) and lrc_file_url.startswith("http"):
            req = urllib.request.Request(lrc_file_url, headers={"User-Agent": ZING_USER_AGENT})
            with urllib.request.urlopen(req, timeout=8) as resp:
                raw = resp.read()
                if raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                lrc_text = raw.decode("utf-8", errors="ignore").strip()
                if lrc_text:
                    LYRIC_CACHE[encode_id] = (lrc_text, now + STREAM_CACHE_TTL)
                    return lrc_text
    except Exception as e:
        logger.debug("Không tải được lyric Zing cho %s: %s", encode_id, e)
    return None


def _zing_search_songs_list(query: str, count: int = 18) -> List[dict]:
    """Tìm danh sách bài hát trên Zing MP3 (kết hợp /api/v2/search và /api/v2/search/multi)."""
    songs: List[dict] = []
    seen_ids = set()

    # 1. Tìm chuyên biệt theo type=song (trả về tới 18 bài để chọn đúng ca sĩ nhất)
    try:
        res = _zing_api_get(
            "/api/v2/search",
            query_params={"q": query, "type": "song", "page": "1", "count": str(count)},
            hash_params={"type": "song", "page": "1", "count": str(count)},
        )
        if res.get("err") == 0:
            for item in (res.get("data") or {}).get("items") or []:
                eid = item.get("encodeId")
                if eid and eid not in seen_ids:
                    seen_ids.add(eid)
                    songs.append(item)
    except Exception as e:
        logger.warning("Zing /api/v2/search error for '%s': %s", query, e)

    # 2. Nếu chưa có kết quả, thử thêm /api/v2/search/multi
    if not songs:
        try:
            res_m = _zing_api_get(
                "/api/v2/search/multi",
                query_params={"q": query},
                hash_params={},
            )
            if res_m.get("err") == 0:
                mdata = res_m.get("data") or {}
                top = mdata.get("top")
                if isinstance(top, dict) and top.get("objectType") == "song":
                    eid = top.get("encodeId")
                    if eid and eid not in seen_ids:
                        seen_ids.add(eid)
                        songs.append(top)
                for item in mdata.get("songs") or []:
                    eid = item.get("encodeId")
                    if eid and eid not in seen_ids:
                        seen_ids.add(eid)
                        songs.append(item)
        except Exception as e:
            logger.warning("Zing /api/v2/search/multi error for '%s': %s", query, e)

    return songs


def search_zingmp3(song: str, artist: str = "", require_artist_match: bool = True) -> Optional[dict]:
    """
    Tìm bài hát trên Zing MP3, chấm điểm ưu tiên khớp tên ca sĩ (nếu có)
    và kiểm tra lấy được stream MP3 phát miễn phí (bỏ qua bài khóa VIP nếu có bản khác).
    """
    full_query = f"{song} {artist}".strip()
    logger.info("Searching Zing MP3: song='%s', artist='%s' (query='%s')", song, artist, full_query)

    candidates = _zing_search_songs_list(full_query, count=18)

    # Nếu tìm cả "bài hát + ca sĩ" không ra hoặc ít kết quả, tìm thêm theo riêng tên bài hát để lọc ca sĩ
    if artist and len(candidates) < 5:
        seen = {c.get("encodeId") for c in candidates}
        for extra in _zing_search_songs_list(song, count=18):
            eid = extra.get("encodeId")
            if eid and eid not in seen:
                seen.add(eid)
                candidates.append(extra)

    if not candidates:
        return None

    # Lọc các bài hát cho phép stream miễn phí (streamingStatus == 1; 2 thường là VIP)
    scored: List[Tuple[float, dict]] = []
    for idx, item in enumerate(candidates):
        if not item.get("encodeId"):
            continue
        # streamingStatus == 2 là bài VIP không cho nghe miễn phí
        is_free = (item.get("streamingStatus", 1) == 1) and not item.get("isWorldWide") is False
        s_title = item.get("title") or ""
        s_artist = item.get("artistsNames") or ""
        sc = score_track_match(s_title, s_artist, song, artist, rank_index=idx)
        if not is_free and item.get("streamingStatus") == 2:
            sc -= 500.0  # Đẩy bài khóa VIP xuống cuối
        scored.append((sc, item))

    scored.sort(key=lambda x: x[0], reverse=True)

    # Thử lấy link stream cho tối đa 5 ứng viên điểm cao nhất
    for sc, chosen in scored[:5]:
        # Khi require_artist_match=True và có truyền artist, bắt buộc bài trên Zing phải khớp đúng ca sĩ đó (sc >= 150).
        # Nếu Zing không có bản của ca sĩ đó, trả về None để hệ thống tự động tìm sang SoundCloud đúng ca sĩ!
        if artist and require_artist_match:
            min_required_score = 150.0
        else:
            min_required_score = 35.0
        if sc < min_required_score:
            continue

        encode_id = chosen["encodeId"]
        stream_url = _zing_fetch_stream_url(encode_id)
        if not stream_url:
            logger.info("Zing track %s (%s - %s) has no free stream (VIP?), trying next...",
                        encode_id, chosen.get("title"), chosen.get("artistsNames"))
            continue

        track_id = f"zm_{encode_id}"
        headers = {
            "User-Agent": ZING_USER_AGENT,
            "Referer": f"{ZING_API_URL}/",
        }
        STREAM_CACHE[track_id] = (stream_url, headers, encode_id, time.time() + STREAM_CACHE_TTL)

        lyric_url = ""
        if chosen.get("hasLyric"):
            lyric_url = f"/lyric/{track_id}.lrc"

        logger.info(
            "Selected Zing MP3 [score=%.1f]: %s - %s (id=%s)",
            sc, chosen.get("title"), chosen.get("artistsNames"), encode_id
        )
        return {
            "track_id": track_id,
            "title": chosen.get("title") or song,
            "artist": chosen.get("artistsNames") or artist or "Zing MP3",
            "duration": int(chosen.get("duration") or 0),
            "lyric_url": lyric_url,
            "source": "zingmp3",
        }

    return None


# =====================================================================
#  Nguồn 2 (Dự phòng): SoundCloud (Đã bỏ hoàn toàn YouTube)
# =====================================================================

def pick_best_audio_url(entry: dict) -> Tuple[Optional[str], dict]:
    """Chọn URL audio tốt nhất (tránh bản preview 30s của SoundCloud Go+)."""
    headers = entry.get("http_headers") or {}
    formats = entry.get("formats") or []

    full_formats = [
        f for f in formats
        if f.get("url")
        and "preview" not in str(f.get("format_id", "")).lower()
        and "preview" not in str(f.get("url", "")).lower()
    ]
    candidates = full_formats or [f for f in formats if f.get("url")]

    if candidates:
        def score(f: dict) -> tuple:
            proto = str(f.get("protocol", "")).lower()
            ext = str(f.get("ext", "")).lower()
            is_http = 1 if proto in ("http", "https") else 0
            is_mp3 = 1 if ext == "mp3" else 0
            abr = float(f.get("abr") or f.get("tbr") or 0)
            return (is_http, is_mp3, abr)

        best = max(candidates, key=score)
        return best["url"], best.get("http_headers") or headers

    return entry.get("url"), headers


def search_soundcloud(song: str, artist: str = "") -> Optional[dict]:
    """Dự phòng tìm nhạc trên SoundCloud, chấm điểm ưu tiên đúng tên ca sĩ."""
    query = f"{song} {artist}".strip()
    opts = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "ignoreerrors": True,
        "source_address": "0.0.0.0",
        "format": "bestaudio/best",
    }
    try:
        logger.info("Searching SoundCloud fallback: song='%s', artist='%s'", song, artist)
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"scsearch8:{query}", download=False)
            entries = [e for e in (info.get("entries") or []) if e] if info else []
            if not entries:
                return None

            scored_entries = []
            for idx, e in enumerate(entries):
                stream_url, headers = pick_best_audio_url(e)
                if not stream_url:
                    continue
                dur = int(e.get("duration") or 0)
                is_preview = "preview" in stream_url.lower() or (0 < dur <= 35)
                e_title = e.get("title") or ""
                e_artist = e.get("artist") or e.get("creator") or e.get("uploader") or ""

                match_sc = score_track_match(e_title, e_artist, song, artist, rank_index=idx)
                if is_preview:
                    match_sc -= 300.0
                elif dur < 60:
                    match_sc -= 80.0

                scored_entries.append((match_sc, dur, e, stream_url, headers))

            if not scored_entries:
                return None

            scored_entries.sort(key=lambda x: x[0], reverse=True)
            best_sc, dur, entry, stream_url, headers = scored_entries[0]
            if best_sc < 20.0:
                return None

            track_id = f"sc_{entry.get('id', int(time.time()))}"
            webpage_url = entry.get("webpage_url") or ""
            STREAM_CACHE[track_id] = (stream_url, headers, webpage_url, time.time() + STREAM_CACHE_TTL)

            artist_display = entry.get("artist") or entry.get("creator") or entry.get("uploader") or "SoundCloud"
            logger.info("Selected SoundCloud [score=%.1f]: %s - %s", best_sc, entry.get("title"), artist_display)
            return {
                "track_id": track_id,
                "title": entry.get("title") or query,
                "artist": artist_display,
                "duration": dur,
                "lyric_url": "",
                "source": "soundcloud",
            }
    except Exception as e:
        logger.warning("SoundCloud search error for '%s': %s", query, e)
        return None


# =====================================================================
#  Giải mã lại stream URL khi phát (/play/{track_id}.mp3)
# =====================================================================

def resolve_stream_for_play(track_id: str) -> Tuple[str, dict]:
    now = time.time()
    cached = STREAM_CACHE.get(track_id)
    if cached and cached[3] > now:
        return cached[0], cached[1]

    # Cache hết hạn hoặc server vừa restart: tự động lấy lại link mới
    if track_id.startswith("zm_"):
        encode_id = track_id[3:]
        stream_url = _zing_fetch_stream_url(encode_id)
        if not stream_url:
            raise HTTPException(status_code=404, detail="Không lấy được stream Zing MP3 cho bài hát này")
        headers = {
            "User-Agent": ZING_USER_AGENT,
            "Referer": f"{ZING_API_URL}/",
        }
        STREAM_CACHE[track_id] = (stream_url, headers, encode_id, time.time() + STREAM_CACHE_TTL)
        return stream_url, headers

    if track_id.startswith("sc_"):
        webpage_url = cached[2] if cached and cached[2] else ""
        if not webpage_url:
            raise HTTPException(status_code=404, detail="Track SoundCloud đã hết hạn cache, vui lòng tìm lại")
        opts = {
            "format": "bestaudio/best",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "source_address": "0.0.0.0",
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(webpage_url, download=False)
            stream_url, headers = pick_best_audio_url(info)
            if not stream_url:
                raise RuntimeError("No playable SoundCloud audio stream found")
            STREAM_CACHE[track_id] = (stream_url, headers, webpage_url, time.time() + STREAM_CACHE_TTL)
            return stream_url, headers

    raise HTTPException(status_code=404, detail=f"Unsupported track_id: {track_id}")


# =====================================================================
#  HTTP Endpoints cho ESP32 Otto Robot / Xiaozhi
# =====================================================================

@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": "Otto Music Server (Zing MP3 -> SoundCloud)",
        "sources": ["zingmp3", "soundcloud"],
        "uptime": int(time.time() - START_TIME),
        "cached_tracks": len(STREAM_CACHE),
        "ytdlp_version": yt_dlp.version.__version__,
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

    # 1. Ưu tiên số 1: Zing MP3 (khớp chính xác cả bài hát + ca sĩ nếu có yêu cầu ca sĩ)
    result = search_zingmp3(parsed_song, parsed_artist, require_artist_match=True)

    # 2. Dự phòng số 2: SoundCloud (tìm đúng bài hát + ca sĩ trên SoundCloud nếu Zing không có bản của ca sĩ đó hoặc bị khóa VIP)
    if not result:
        result = search_soundcloud(parsed_song, parsed_artist)

    # 3. Nếu cả Zing và SoundCloud đều không có bản của đúng ca sĩ đó, phát bản phổ biến nhất của bài hát trên Zing MP3
    if not result and parsed_artist:
        result = search_zingmp3(parsed_song, "", require_artist_match=False)

    if not result:
        q_disp = f"{parsed_song} - {parsed_artist}" if parsed_artist else parsed_song
        raise HTTPException(status_code=404, detail=f"Không tìm thấy bài hát '{q_disp}' trên Zing MP3 và SoundCloud")

    resp = {
        "title": result["title"],
        "artist": result["artist"],
        "audio_url": f"/play/{result['track_id']}.mp3",
        "duration": result["duration"],
        "source": result["source"],
    }
    if result.get("lyric_url"):
        resp["lyric_url"] = result["lyric_url"]
    return resp


@app.get("/lyric/{track_id}.lrc", response_class=PlainTextResponse)
def get_lyric(track_id: str):
    if not track_id.startswith("zm_"):
        raise HTTPException(status_code=404, detail="Lyrics only available for Zing MP3 tracks")
    encode_id = track_id[3:]
    lrc = _zing_fetch_lyric_lrc(encode_id)
    if not lrc:
        raise HTTPException(status_code=404, detail="No lyric found")
    return PlainTextResponse(content=lrc, media_type="text/plain; charset=utf-8")


@app.get("/play/{track_id}.mp3")
def play_mp3(track_id: str):
    try:
        stream_url, http_headers = resolve_stream_for_play(track_id)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Failed to resolve stream for %s: %s", track_id, e)
        raise HTTPException(status_code=500, detail=f"Failed to fetch audio: {e}")

    # Chuyển hóa qua ffmpeg thành luồng MP3 CBR 128kbps 44.1kHz sạch (không dính thẻ ID3/ảnh bìa lớn làm nghẽn bộ đệm ESP32)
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
  <title>Otto Music Server</title>
  <style>
    body { font-family: system-ui, sans-serif; background: #0f172a; color: #e2e8f0; max-width: 640px; margin: 40px auto; padding: 0 16px; }
    .card { background: #1e293b; padding: 20px; border-radius: 12px; }
    input { width: 100%; padding: 10px; margin: 8px 0; border-radius: 8px; border: 1px solid #334155; background: #0f172a; color: #fff; box-sizing: border-box; }
    button { padding: 10px 18px; border: none; border-radius: 8px; background: #8b5cf6; color: #fff; font-weight: 600; cursor: pointer; }
    button:hover { background: #7c3aed; }
    pre { background: #0f172a; padding: 12px; border-radius: 8px; overflow-x: auto; font-size: 13px; }
    audio { width: 100%; margin-top: 12px; }
  </style>
</head>
<body>
  <div class="card">
    <h2>🎵 Otto Music Server (Zing MP3 + SoundCloud)</h2>
    <p>Ưu tiên số 1: <b>Zing MP3</b> (chuẩn tên ca sĩ & lời bài hát) → Dự phòng: <b>SoundCloud</b>:</p>
    <input id="song" placeholder="Tên bài hát (vd: Nơi Này Có Anh)" value="Nơi Này Có Anh" />
    <input id="artist" placeholder="Ca sĩ (tùy chọn, vd: Sơn Tùng M-TP)" value="Sơn Tùng" />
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
      out.textContent = 'Đang tìm bài hát...';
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
