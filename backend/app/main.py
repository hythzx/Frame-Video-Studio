"""Generic yt-dlp extractor with optional X and Bilibili platform adapters."""
import asyncio
import http.cookiejar
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError
from .security import validate_media_url
from .filenames import tweet_body, tweet_id_from_url, tweet_video_stem

app = FastAPI(title="Frame Video Studio API", docs_url=None, redoc_url=None)


def _prefer_official_cdn(data: dict) -> None:
    """把 B 站 playurl 响应中 P2P(mcdn) 的 base_url 替换为 backupUrl 里的官方 CDN。

    mcdn 节点在部分运营商网络不可达；backupUrl 为同一资源的官方 CDN 地址。
    无可用 backup 时保持原样，失败模式安全。
    """
    dash = ((data.get("data") or {}).get("dash")) or data.get("dash") or {}
    for streams in (dash.get("video"), dash.get("audio")):
        for stream in streams or []:
            base = stream.get("baseUrl") or stream.get("base_url") or ""
            if "mcdn" not in base:
                continue
            candidates = [u for u in (stream.get("backupUrl") or stream.get("backup_url") or [])
                          if "mcdn" not in u]
            candidates.sort(key=lambda u: "bilivideo.com" not in u)
            if candidates:
                stream["baseUrl"] = candidates[0]


def _is_playurl_api(url: str) -> bool:
    """按路径精确判断是否 B 站 playurl 接口；下载直链的 query 含 gen=playurlv3，不可用子串匹配。"""
    return urlsplit(url).path.endswith("/playurl")


def _rewrite_playinfo_html(html: str) -> str:
    """改写网页内嵌 __playinfo__ 中的 mcdn CDN 地址；无变化时原样返回。"""
    match = re.search(r"(window\.__playinfo__\s*=\s*)(\{.*?\})\s*</script>", html, re.S)
    if not match:
        return html
    try:
        data = json.loads(match.group(2))
    except ValueError:
        return html
    _prefer_official_cdn(data)
    rewritten = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if rewritten == match.group(2):
        return html
    return html[:match.start(2)] + rewritten + html[match.end(2):]


class _RereadResponse:
    """替换 payload 后的只读响应包装，透传原响应的其余属性。"""

    def __init__(self, resp, payload: bytes):
        self._resp = resp
        self._payload = payload
        self._pos = 0

    def read(self, n=-1):
        remaining = self._payload[self._pos:]
        if n == -1:
            chunk = remaining
        else:
            chunk = remaining[:n]
        self._pos += len(chunk)
        return chunk

    def __getattr__(self, name):
        return getattr(self._resp, name)

    def close(self):
        self._resp.close()


def _rewrite_bili_response(resp, url: str):
    """拦截 B 站播放数据响应，把 P2P(mcdn) 的 CDN 替换为官方备用 CDN。

    登录态下播放数据内嵌在视频页 HTML（window.__playinfo__），匿名时走
    /playurl 接口。read 会消耗原响应流：无论是否发生改写都必须返回可重读
    的包装，否则 yt-dlp 拿到空页面（症状为 "Unable to extract initial
    state"）。无 mcdn 或结构不符时原样透传，失败模式安全。
    """
    try:
        if "bilibili.com/video/" in url:
            text = resp.read().decode("utf-8", "replace")
            return _RereadResponse(resp, _rewrite_playinfo_html(text).encode())
        if not _is_playurl_api(url):
            return resp
        payload = resp.read()
        try:
            data = json.loads(payload)
        except ValueError:
            return _RereadResponse(resp, payload)
        _prefer_official_cdn(data)
        return _RereadResponse(resp, json.dumps(data).encode())
    except Exception:
        return resp


def _install_bili_cdn_patch() -> None:
    """在 YoutubeDL.urlopen（所有请求的必经之路）上安装 B 站响应改写。"""
    orig_urlopen = YoutubeDL.urlopen

    def patched_urlopen(self, req, *args, **kwargs):
        validate_media_url(getattr(req, "url", "") or "",
                           resolve=_dns_resolve_check_enabled(), allow_http=True)
        resp = orig_urlopen(self, req, *args, **kwargs)
        return _rewrite_bili_response(resp, getattr(req, "url", "") or "")

    YoutubeDL.urlopen = patched_urlopen


_install_bili_cdn_patch()

STATUS = re.compile(r"^/(?:[^/]+/status|i/(?:web/)?status)/(\d+)(?:/.*)?$", re.I)
X_HOSTS = {"x.com", "www.x.com", "twitter.com", "www.twitter.com",
           "mobile.twitter.com", "mobile.x.com"}
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com",
                 "music.youtube.com", "youtu.be", "www.youtu.be"}
BILI_HOSTS = {"bilibili.com", "www.bilibili.com", "m.bilibili.com", "b23.tv"}
MAX_DURATION = int(os.getenv("MAX_DURATION_SECONDS", "3600"))
MAX_BYTES = int(os.getenv("MAX_DOWNLOAD_MB", "1024")) * 1024 * 1024


class VideoRequest(BaseModel):
    url: str = Field(min_length=12, max_length=2048)


class DownloadRequest(VideoRequest):
    format_id: str = Field(min_length=1, max_length=120)


class AudioRequest(VideoRequest):
    audio_format: str = Field(pattern=r"^(mp3|m4a)$")


class SubtitleRequest(VideoRequest):
    language: str = Field(min_length=1, max_length=40)
    subtitle_format: str = Field(pattern=r"^(vtt|srt)$")
    automatic: bool = False


def canonical_url(value: str) -> tuple[str, str]:
    """Accept public HTTPS media pages; yt-dlp decides whether supported."""
    try:
        url = validate_media_url(value, allow_http=False)
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.port is not None:
            raise ValueError("页面链接不允许指定端口")
        if host in X_HOSTS:
            match = STATUS.fullmatch(parts.path.rstrip("/"))
            if not match:
                raise ValueError("请输入 X 推文 status 链接")
            return f"https://x.com/i/status/{match.group(1)}", "x"
        if host in YOUTUBE_HOSTS:
            return url, "youtube"
        if host in BILI_HOSTS:
            return url, "bilibili"
        return url, "other"
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, f"请输入有效的公网 HTTPS 媒体链接：{exc}") from exc

X_COOKIE_DOMAINS = (".x.com", ".twitter.com")
BILI_COOKIE_DOMAINS = (".bilibili.com",)
YOUTUBE_COOKIE_DOMAINS = (".youtube.com",)


def _cookie_jar_from_env(env_name: str, domains: tuple) -> http.cookiejar.CookieJar | None:
    """从环境变量（格式：name=value; name=value）构造登录 cookie。

    登录态可解锁受限内容与更优 CDN；未配置时保持匿名访问。
    """
    raw = os.getenv(env_name, "").strip()
    if not raw:
        return None
    jar = http.cookiejar.CookieJar()
    for domain in domains:
        for pair in raw.split(";"):
            name, sep, value = pair.strip().partition("=")
            if not sep or not name or not value:
                continue
            jar.set_cookie(http.cookiejar.Cookie(
                version=0, name=name, value=value, port=None, port_specified=False,
                domain=domain, domain_specified=True, domain_initial_dot=True,
                path="/", path_specified=True, secure=True, expires=None,
                discard=True, comment=None, comment_url=None, rest={},
            ))
    return jar if jar else None


def _twitter_cookie_jar() -> http.cookiejar.CookieJar | None:
    return _cookie_jar_from_env("TWITTER_COOKIES", X_COOKIE_DOMAINS)


def _apply_cookies(ydl) -> None:
    """把各平台登录 cookie 注入 YoutubeDL 的全局 cookiejar。

    新版 yt-dlp 已不支持 cookiejar 选项，只能在构造后写入其全局 jar。
    """
    jars = [
        _twitter_cookie_jar(),
        _cookie_jar_from_env("YOUTUBE_COOKIES", YOUTUBE_COOKIE_DOMAINS),
    ]
    if not _bili_cookies_disabled:
        jars.append(_cookie_jar_from_env("BILI_COOKIES", BILI_COOKIE_DOMAINS))
    for jar in jars:
        if jar is None:
            continue
        for cookie in jar:
            ydl.cookiejar.set_cookie(cookie)


# B 站登录 cookie 被服务端吊销后的降级标记：携带已失效 SESSDATA 会命中风控页
# （页面缺少初始状态数据）导致解析彻底失败，而游客模式可正常解析。置位后请求
# 不再携带 B 站 cookie；进程重启后重新探测，更换新 cookie 同样以重启生效。
_bili_cookies_disabled = False


def extract(url: str) -> dict:
    try:
        return _extract_once(url)
    except DownloadError as exc:
        global _bili_cookies_disabled
        # 仅对配置过 B 站 cookie 的 B 站请求做游客模式降级重试；重试仍失败
        # 时向上抛出原始错误，避免掩盖真实原因。
        if ("bilibili.com" in url
                and not _bili_cookies_disabled
                and _cookie_jar_from_env("BILI_COOKIES", BILI_COOKIE_DOMAINS)):
            _bili_cookies_disabled = True
            try:
                return _extract_once(url)
            except (DownloadError, ValueError):
                raise HTTPException(422, f"解析失败：{str(exc)[:260]}") from exc
        raise HTTPException(422, f"解析失败：{str(exc)[:260]}") from exc
    except ValueError as exc:
        raise HTTPException(422, f"解析失败：{str(exc)[:260]}") from exc


def _extract_once(url: str) -> dict:
    # 异常保持原始类型（DownloadError / ValueError），由 extract 统一转换为
    # HTTPException：降级判断需要依据原始异常类型。
    opts = {
        "quiet": True, "no_warnings": True, "noplaylist": True,
        "skip_download": True, "socket_timeout": 15,
        "extractor_retries": 2, "retries": 2,
        "ignoreerrors": False,
    }
    validate_media_url(url, resolve=_dns_resolve_check_enabled())
    with YoutubeDL(opts) as ydl:
        _apply_cookies(ydl)
        data = ydl.extract_info(url, download=False)
    if not data:
        raise ValueError("未找到可下载的视频。")
    if data.get("_type") == "playlist":
        entries = [e for e in data.get("entries", []) if e]
        if not entries:
            raise ValueError("未找到可下载的视频。")
        data = entries[0]
    duration = data.get("duration")
    if duration and duration > MAX_DURATION:
        raise ValueError("视频时长超过服务限制。")
    return data


def _twitter_choices(data: dict) -> list:
    result = []
    seen = set()
    for f in data.get("formats") or []:
        # Progressive MP4: contains audio + video and can be downloaded without merging.
        # X 不再为渐进式直链上报编解码信息：None 表示未知而非无流，仅拒绝明确的 "none"。
        if (f.get("ext") != "mp4" or
            f.get("vcodec") == "none" or
            f.get("acodec") == "none" or
            f.get("protocol") not in ("https", "http")):
            continue
        fid = str(f.get("format_id", ""))
        if not fid or fid in seen:
            continue
        seen.add(fid)
        size = f.get("filesize") or f.get("filesize_approx")
        result.append({
            "id": fid,
            "width": f.get("width"),
            "height": f.get("height"),
            "bitrate": f.get("tbr"),
            "size": size,
            "label": f"{f.get('height') or '?'}p",
        })
    result.sort(key=lambda f: (f["height"] or 0, f["bitrate"] or 0), reverse=True)
    return result


def _dash_choices(data: dict) -> list:
    """DASH 分离流平台（YouTube / B 站）：avc1 视频流配最高码率音频，ffmpeg 合并输出 MP4。"""
    formats = data.get("formats") or []
    videos = {}
    for f in formats:
        if (f.get("vcodec") in (None, "none") or
            f.get("acodec") != "none" or
            f.get("protocol") != "https" or
            not f.get("height")):
            continue
        # 同分辨率优先 avc1（保证合并后为 MP4 容器），其次取码率更高者。
        key = (str(f.get("vcodec", "")).startswith("avc1"), f.get("tbr") or 0)
        if f["height"] not in videos or key > videos[f["height"]][0]:
            videos[f["height"]] = (key, f)
    audios = [f for f in formats
              if f.get("acodec") not in (None, "none")
              and f.get("vcodec") in (None, "none")
              and f.get("protocol") == "https"]
    if not audios or not videos:
        return []
    # m4a 音频与 avc1 视频合并后 MP4 兼容性最好。
    audio = max(audios, key=lambda f: (f.get("ext") == "m4a", f.get("tbr") or 0))
    result = []
    for height, (_, v) in videos.items():
        result.append({
            "id": f"{v['format_id']}+{audio['format_id']}",
            "width": v.get("width"),
            "height": height,
            "bitrate": (v.get("tbr") or 0) + (audio.get("tbr") or 0),
            "size": v.get("filesize") or v.get("filesize_approx"),
            "label": f"{height}p",
        })
    result.sort(key=lambda f: f["height"], reverse=True)
    return result


def subtitle_choices(data: dict) -> list:
    tracks = []
    for automatic, field in ((False, "subtitles"), (True, "automatic_captions")):
        for language, formats in (data.get(field) or {}).items():
            if isinstance(formats, list) and formats:
                tracks.append({"language": language, "automatic": automatic})
    return sorted(tracks, key=lambda t: (t["automatic"], t["language"]))


def audio_available(data: dict) -> bool:
    return any(
        f.get("acodec") not in (None, "none")
        or (f.get("acodec") is None and f.get("vcodec") != "none"
            and f.get("ext") == "mp4" and f.get("protocol") in ("https", "http"))
        for f in (data.get("formats") or [])
    )


def _hls_choices(data: dict) -> list:
    """HLS variants containing video and audio, handled by yt-dlp native HLS."""
    result = []
    for f in data.get("formats") or []:
        if (f.get("protocol") != "m3u8_native" or f.get("ext") != "mp4"
                or f.get("vcodec") in (None, "none")
                or f.get("acodec") in (None, "none")):
            continue
        fid = str(f.get("format_id") or "")
        if not fid:
            continue
        h = f.get("height")
        result.append({
            "id": fid, "width": f.get("width"), "height": h,
            "bitrate": f.get("tbr"), "size": f.get("filesize") or f.get("filesize_approx"),
            "label": f"{h}p" if h else "自动", "source": "hls",
        })
    return result


def choices(data: dict, platform: str) -> list:
    """Prefer compatible MP4/DASH/HLS formats independent of platform."""
    progressive = [dict(c, source="mp4") for c in _twitter_choices(data)]
    dash = [dict(c, source="dash") for c in _dash_choices(data)]
    hls = _hls_choices(data)
    # Preserve the previous DASH preference for YouTube and Bilibili.
    preferred = dash + progressive + hls if platform in ("youtube", "bilibili") else progressive + dash + hls
    seen_ids, seen_heights = set(), set()
    result = []
    for item in preferred:
        if item["id"] in seen_ids:
            continue
        seen_ids.add(item["id"])
        height = item.get("height")
        if height is not None and height in seen_heights:
            continue
        if height is not None:
            seen_heights.add(height)
        result.append(item)
    return sorted(result, key=lambda f: (f.get("height") or 0, f.get("bitrate") or 0), reverse=True)

@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.post("/api/extract")
async def inspect_video(request: VideoRequest):
    url, platform = canonical_url(request.url)
    data = await asyncio.to_thread(extract, url)
    formats = choices(data, platform)
    subtitles = subtitle_choices(data)
    audio = audio_available(data)
    if not formats and not audio and not subtitles:
        raise HTTPException(422, "未发现可下载的视频、音频或字幕。")
    thumbnail = data.get("thumbnail")
    if thumbnail and thumbnail.startswith("http://"):
        thumbnail = "https://" + thumbnail[7:]
    video_id = str(data.get("id", ""))
    thumbnail = await asyncio.to_thread(
        _localize_thumbnail, platform, video_id, thumbnail)
    await asyncio.to_thread(
        _record_history, url, platform, data, formats, thumbnail)
    return {
        "platform_name": (str(data.get("extractor_key") or data.get("extractor") or "其他平台")[:64] if platform == "other" else {"x": "X / Twitter", "youtube": "YouTube", "bilibili": "哔哩哔哩"}.get(platform, platform)),
        "id": str(data.get("id", "")),
        "title": data.get("title") or "Untitled video",
        "description": (data.get("description") or "")[:400],
        "thumbnail": thumbnail,
        "duration": data.get("duration"),
        "uploader": data.get("uploader") or data.get("channel") or "",
        "url": url,
        "platform": platform,
        "formats": formats,
        "audio_available": audio,
        "subtitles": subtitles,
    }


def resolve_requested_format(format_id: str, formats: list) -> str | None:
    """把请求的画质解析为当前提取结果中可用的格式。

    YouTube 等平台的格式 ID（含 -drc 等后缀）在多次提取之间并不稳定：
    精确匹配失败时，按请求的视频流分辨率就近降级（不超过请求值），
    而不是直接报"画质不可用"。
    """
    if format_id == "best":
        return formats[0]["id"] if formats else None
    ids = {x["id"] for x in formats}
    if format_id in ids:
        return format_id
    parts = format_id.split("+")
    requested_video = parts[0]
    requested_audio = parts[1] if len(parts) > 1 else None
    requested_height = next(
        (f["height"] for f in formats if f["id"].split("+")[0] == requested_video and f["height"]),
        None)
    with_height = [f for f in formats if f["height"]]
    # 降级前提：请求中至少音频流仍存在；音视频流均已消失则无有意义的替代。
    audio_exists = requested_audio and any(
        f["id"].split("+")[-1] == requested_audio for f in with_height)
    if requested_height:
        # 视频流仍在：就近降级到不超过请求分辨率的最近画质。
        candidates = [f for f in with_height if f["height"] <= requested_height]
        best = max(candidates or with_height, key=lambda f: f["height"], default=None)
    elif audio_exists:
        # 视频流已不存在、无法得知请求高度：提供当前最高可用画质。
        best = max(with_height, key=lambda f: f["height"], default=None)
    else:
        best = None
    return best["id"] if best else None


def download_video(url: str, format_id: str, folder: Path, platform: str) -> Path:
    # Re-extract server-side: never accept a user-supplied CDN address.
    data = extract(url)
    formats = choices(data, platform)
    resolved = resolve_requested_format(format_id, formats)
    if not resolved:
        raise ValueError("该画质已不可用，且没有可降级的替代画质，请重新解析。")
    opts = {
        "quiet": True, "no_warnings": True, "noplaylist": True,
        "format": resolved, "outtmpl": str(folder / "video.%(ext)s"),
        "postprocessors": [{"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}],
        "merge_output_format": "mp4",
        "max_filesize": MAX_BYTES, "socket_timeout": 15,
        "retries": 2, "continuedl": False, "nopart": True,
    }
    with YoutubeDL(opts) as ydl:
        _apply_cookies(ydl)
        ydl.download([url])
    # 分离流经 ffmpeg 合并后输出 video.mp4；按实际产物匹配以防扩展名差异。
    output = next(folder.glob("video.mp4"), None)
    if not output or not output.is_file():
        raise ValueError("没有生成可下载的视频文件。")
    if output.stat().st_size > MAX_BYTES:
        raise ValueError("文件超出大小限制。")
    if platform == "x":
        tweet_id = tweet_id_from_url(url) or str(data.get("id") or "")
        name = tweet_video_stem(tweet_body(data), tweet_id) + ".mp4"
        output = output.rename(folder / name)
    return output


@app.get("/api/history")
async def extraction_history():
    from .tasks.routes import get_store
    return get_store().list_history()


@app.post("/api/download")
async def download(request: DownloadRequest):
    url, platform = canonical_url(request.url)
    folder = Path(tempfile.mkdtemp(prefix="xvideo-"))
    try:
        output = await asyncio.to_thread(
            download_video, url, request.format_id, folder, platform)
        return FileResponse(
            output, media_type="video/mp4",
            filename=output.name if platform == "x" else f"video-{url.rsplit('/', 1)[-1]}.mp4",
            background=BackgroundTask(shutil.rmtree, folder, ignore_errors=True),
        )
    except (DownloadError, ValueError) as exc:
        shutil.rmtree(folder, ignore_errors=True)
        raise HTTPException(422, f"下载失败：{str(exc)[:260]}") from exc
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise


_COVER_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,120}$")


def _covers_dir() -> Path:
    return Path(os.getenv("FRAME_DATA_DIR", "/data")) / "covers"


def _localize_thumbnail(platform: str, video_id: str, thumbnail: str | None) -> str | None:
    """把封面下载到本机并以视频 ID 命名，返回同源引用。

    第三方 CDN（如 B 站 hdslb.com）有防盗链且可能为 http 混合内容，
    引用外链在页面上不可靠；下载失败时回退原始 URL，失败模式安全。
    """
    if not thumbnail or not video_id or not _COVER_NAME.fullmatch(video_id):
        return thumbnail
    try:
        validate_media_url(thumbnail, allow_http=True, resolve=True)
    except ValueError:
        return None
    suffix = Path(urlsplit(thumbnail).path).suffix or ".jpg"
    if not _COVER_NAME.fullmatch(suffix.lstrip(".")):
        suffix = ".jpg"
    target = _covers_dir() / f"{video_id}{suffix}"
    if not target.exists():
        try:
            class _CheckedRedirect(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, req, fp, code, msg, headers, newurl):
                    validate_media_url(newurl, allow_http=True, resolve=True)
                    return super().redirect_request(req, fp, code, msg, headers, newurl)

            req = urllib.request.Request(thumbnail, headers={"User-Agent": "Mozilla/5.0"})
            opener = urllib.request.build_opener(_CheckedRedirect())
            with opener.open(req, timeout=15) as r:
                payload = r.read(5 * 1024 * 1024 + 1)
            if not payload or len(payload) > 5 * 1024 * 1024:
                return thumbnail
            _covers_dir().mkdir(parents=True, exist_ok=True)
            tmp = target.with_name(target.name + ".part")
            tmp.write_bytes(payload)
            os.replace(tmp, target)
        except Exception:
            return thumbnail
    return f"/api/covers/{target.name}"


@app.get("/api/covers/{name}")
async def cover_image(name: str):
    if not _COVER_NAME.fullmatch(name):
        raise HTTPException(404, "封面不存在")
    path = _covers_dir() / name
    if not path.is_file():
        raise HTTPException(404, "封面不存在")
    media = "image/webp" if name.endswith(".webp") else "image/jpeg"
    return FileResponse(path, media_type=media,
                        headers={"Cache-Control": "public, max-age=86400"})


def _record_history(url: str, platform: str, data: dict, formats: list,
                    thumbnail: str | None = None) -> None:
    """解析成功后记录到历史表；失败静默，不影响解析响应。"""
    try:
        from .tasks.routes import get_store
        get_store().record_extraction(
            platform=(str(data.get("extractor_key") or data.get("extractor") or "other")[:64] if platform == "other" else platform),
            url=url, video_id=str(data.get("id", "")),
            title=str(data.get("title") or "")[:200],
            description=(data.get("description") or "")[:400],
            thumbnail=thumbnail,
            duration=data.get("duration"),
            uploader=str(data.get("uploader") or data.get("channel") or ""),
            formats_json=json.dumps(formats, ensure_ascii=False))
    except Exception:
        pass


def _media_options(folder: Path) -> dict:
    return {
        "quiet": True, "no_warnings": True, "noplaylist": True,
        "outtmpl": str(folder / "media.%(ext)s"),
        "max_filesize": MAX_BYTES, "socket_timeout": 15,
        "retries": 2, "nopart": True,
    }


def _run_audio(url: str, fmt: str, folder: Path) -> Path:
    if not audio_available(extract(url)):
        raise ValueError("视频没有可用音轨。")
    opts = _media_options(folder)
    opts.update({
        "format": "bestaudio/best",
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": fmt,
            "preferredquality": "192",
        }],
    })
    with YoutubeDL(opts) as ydl:
        _apply_cookies(ydl)
        ydl.download([url])
    output = folder / f"media.{fmt}"
    if not output.is_file():
        raise ValueError("音频转换没有生成文件。")
    if output.stat().st_size > MAX_BYTES:
        raise ValueError("音频文件超过大小限制。")
    return output


def _run_subtitle(url: str, language: str, fmt: str, automatic: bool, folder: Path) -> Path:
    tracks = subtitle_choices(extract(url))
    if not any(t["language"] == language and t["automatic"] == automatic for t in tracks):
        raise ValueError("字幕轨道不可用，请重新解析。")
    opts = _media_options(folder)
    opts.update({
        "skip_download": True,
        "writesubtitles": not automatic,
        "writeautomaticsub": automatic,
        "subtitleslangs": [language],
        "subtitlesformat": "vtt/srt/best",
        "convertsubtitles": fmt,
    })
    with YoutubeDL(opts) as ydl:
        _apply_cookies(ydl)
        ydl.download([url])
    output = next(iter(folder.glob(f"media.*.{fmt}")), None)
    if not output or not output.is_file():
        raise ValueError("字幕文件未生成，平台可能不提供此格式。")
    if output.stat().st_size > min(MAX_BYTES, 20 * 1024 * 1024):
        raise ValueError("字幕文件超过大小限制。")
    return output


async def _temporary_response(worker, request_url: str, filename: str, mime: str, *args):
    url, _ = canonical_url(request_url)
    folder = Path(tempfile.mkdtemp(prefix="frame-media-"))
    try:
        output = await asyncio.to_thread(worker, url, *args, folder)
        return FileResponse(output, filename=filename, media_type=mime,
                            background=BackgroundTask(shutil.rmtree, folder, ignore_errors=True))
    except (DownloadError, ValueError, HTTPException) as exc:
        shutil.rmtree(folder, ignore_errors=True)
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(422, f"处理失败：{str(exc)[:260]}") from exc
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise


@app.post("/api/audio")
async def download_audio(request: AudioRequest):
    return await _temporary_response(
        _run_audio, request.url, f"audio.{request.audio_format}",
        "audio/mpeg" if request.audio_format == "mp3" else "audio/mp4",
        request.audio_format)


@app.post("/api/subtitle")
async def download_subtitle(request: SubtitleRequest):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", request.language):
        raise HTTPException(422, "字幕语言代码无效。")
    return await _temporary_response(
        _run_subtitle, request.url, f"subtitle.{request.subtitle_format}",
        "text/vtt" if request.subtitle_format == "vtt" else "application/x-subrip",
        request.language, request.subtitle_format, request.automatic)


from .bookmarks import router as bookmarks_router
app.include_router(bookmarks_router)

from .tasks.routes import router as tasks_router
app.include_router(tasks_router)

from .youtube_channels import router as youtube_channels_router
app.include_router(youtube_channels_router)

def _dns_resolve_check_enabled() -> bool:
    """DNS 解析级 SSRF 校验开关。

    默认关闭：本部署所在网络的 DNS 对部分境外域名返回污染应答
    （公网不可达的 A 记录与 2001::1 等 AAAA 记录），解析校验必然误杀；
    出站安全由透明代理网关承担。在 DNS 可信的网络中设 DNS_RESOLVE_CHECK=1 开启。
    """
    return os.getenv("DNS_RESOLVE_CHECK", "") == "1"
