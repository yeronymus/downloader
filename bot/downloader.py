import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

from bot.media import (
    AUDIO_EXTS,
    IMAGE_EXTS,
    TELEGRAM_MAX_AUDIO_BYTES,
    VIDEO_EXTS,
    DownloadError,
    MediaItem,
    compress_video_if_oversized,
    normalize_image,
    probe_media,
    run_cmd,
)

logger = logging.getLogger("media-bot.downloader")

_URL_BODY = r"[!#$%&()*+,\-./0-9:;=?@A-Z\[\\\]^_a-z{|}~]+"
URL_REGEX = re.compile(rf"https?://{_URL_BODY}", re.IGNORECASE)
BARE_URL_REGEX = re.compile(
    r"(?:^|[\s(\[\"'«`,;:!?]|[^\x00-\x7f])"
    r"((?:(?:[a-z0-9-]+\.)?(?:tiktok\.com|instagram\.com|instagr\.am)"
    rf"|(?:www\.|m\.)?youtube\.com/shorts)/{_URL_BODY})",
    re.IGNORECASE,
)
YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com"})
_STRIP_TRAILING_CHARS = ".,;:!?)]}»\"'`"


@dataclass
class FetchResult:
    media: list[MediaItem] = field(default_factory=list)
    audio: list[MediaItem] = field(default_factory=list)


def host_matches(host: str, domain: str) -> bool:
    host = host.lower().rstrip(".")
    domain = domain.lower().rstrip(".")
    return host == domain or host.endswith(f".{domain}")


def validate_supported_url(raw_url: str | None) -> str | None:
    if not raw_url:
        return None
    cleaned = raw_url.strip().lstrip("(<[\"'«`").rstrip(_STRIP_TRAILING_CHARS)
    if not cleaned:
        return None

    if "://" in cleaned:
        scheme_part, rest = cleaned.split("://", 1)
        if scheme_part.lower() not in {"http", "https"}:
            return None
        normalized = f"{scheme_part.lower()}://{rest}"
    else:
        authority = cleaned.split("/", 1)[0]
        if ":" in authority or "@" in authority:
            return None
        normalized = f"https://{cleaned}"

    parsed = urlparse(normalized)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    if parsed.username or parsed.password:
        return None

    host = parsed.hostname.lower().rstrip(".")
    path = parsed.path or ""

    if host in YOUTUBE_HOSTS:
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 2 and parts[0] == "shorts" and parts[1]:
            return normalized
        return None

    if (
        host_matches(host, "tiktok.com")
        or host_matches(host, "instagram.com")
        or host_matches(host, "instagr.am")
    ):
        if path.strip("/"):
            return normalized
        return None

    return None


def extract_supported_url(text: str | None) -> str | None:
    if not text:
        return None
    for match in URL_REGEX.findall(text):
        if validated := validate_supported_url(match):
            return validated
    for match in BARE_URL_REGEX.findall(text):
        if validated := validate_supported_url(match):
            return validated
    return None


def select_cookies(url: str, cookies_dir: Path | None) -> Path | None:
    if not cookies_dir:
        return None
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        return None

    if host_matches(host, "instagram.com") or host_matches(host, "instagr.am"):
        for name in ("instagram.txt", "cookies.txt"):
            candidate = cookies_dir / name
            if candidate.is_file():
                return candidate
        return None

    if host_matches(host, "tiktok.com"):
        candidate = cookies_dir / "tiktok.txt"
        if candidate.is_file():
            return candidate
        return None

    return None


async def _collect_audio_item(file_path: Path) -> MediaItem | None:
    if file_path.stat().st_size > TELEGRAM_MAX_AUDIO_BYTES:
        logger.info("Skipping oversized audio file %s", file_path.name)
        return None
    meta = await probe_media(file_path)
    return MediaItem(
        file_path=file_path,
        kind="audio",
        duration=meta.get("duration"),
        title=meta.get("title"),
        performer=meta.get("performer"),
    )


async def _download_via_ytdlp(
    url: str,
    out_dir: Path,
    cookies: Path | None,
    max_download_mb: int,
    ffmpeg_threads: int,
) -> FetchResult:
    out_dir.mkdir(parents=True, exist_ok=True)
    out_tpl = str(out_dir / "%(id)s_%(autonumber)s.%(ext)s")
    cmd = [
        "yt-dlp",
        "--no-playlist",
        "--no-warnings",
        "--no-exec",
        "--restrict-filenames",
        "--socket-timeout",
        "20",
        "--max-filesize",
        f"{max_download_mb}M",
        "-f",
        "bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080][ext=mp4]/b[height<=1080]/b",
        "--merge-output-format",
        "mp4",
        "-o",
        out_tpl,
    ]
    if cookies:
        cmd.extend(["--cookies", str(cookies)])
    cmd.extend(["--", url])

    rc, _, stderr = await run_cmd(cmd, timeout=120)
    if rc != 0:
        logger.warning("yt-dlp failed (rc=%s) for %s: %s", rc, url, stderr.strip()[-500:])

    result = FetchResult()
    for file in sorted(out_dir.rglob("*")):
        if not file.is_file():
            continue
        ext = file.suffix.lower()
        if ext in VIDEO_EXTS:
            final_file = await compress_video_if_oversized(file, threads=ffmpeg_threads)
            meta = await probe_media(final_file)
            result.media.append(
                MediaItem(
                    file_path=final_file,
                    kind="video",
                    width=meta.get("width"),
                    height=meta.get("height"),
                    duration=meta.get("duration"),
                )
            )
        elif ext in AUDIO_EXTS:
            audio_item = await _collect_audio_item(file)
            if audio_item:
                result.audio.append(audio_item)
        elif ext in IMAGE_EXTS:
            norm_file = await normalize_image(file)
            result.media.append(MediaItem(file_path=norm_file, kind="photo"))

    return result


async def _download_via_gallery_dl(
    url: str,
    out_dir: Path,
    cookies: Path | None,
    ffmpeg_threads: int,
) -> FetchResult:
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        "gallery-dl",
        "--quiet",
        "--directory",
        str(out_dir),
        "--filename",
        "{num:>03}_{filename}.{extension}",
    ]
    if cookies:
        cmd.extend(["--cookies", str(cookies)])
    cmd.extend(["--", url])

    rc, _, stderr = await run_cmd(cmd, timeout=120)
    if rc != 0:
        logger.warning(
            "gallery-dl failed (rc=%s) for %s: %s", rc, url, stderr.strip()[-500:]
        )

    result = FetchResult()
    for file in sorted(out_dir.rglob("*")):
        if not file.is_file():
            continue
        ext = file.suffix.lower()
        if ext in IMAGE_EXTS:
            norm_file = await normalize_image(file)
            result.media.append(MediaItem(file_path=norm_file, kind="photo"))
        elif ext in VIDEO_EXTS:
            final_file = await compress_video_if_oversized(file, threads=ffmpeg_threads)
            meta = await probe_media(final_file)
            result.media.append(
                MediaItem(
                    file_path=final_file,
                    kind="video",
                    width=meta.get("width"),
                    height=meta.get("height"),
                    duration=meta.get("duration"),
                )
            )
        elif ext in AUDIO_EXTS:
            audio_item = await _collect_audio_item(file)
            if audio_item:
                result.audio.append(audio_item)

    return result


async def _download_tiktok_audio_fallback(
    url: str, out_dir: Path, cookies: Path | None
) -> list[MediaItem]:
    out_dir.mkdir(parents=True, exist_ok=True)
    out_tpl = str(out_dir / "%(id)s_audio.%(ext)s")
    cmd = [
        "yt-dlp",
        "--no-playlist",
        "--no-warnings",
        "--no-exec",
        "--restrict-filenames",
        "--socket-timeout",
        "15",
        "--max-filesize",
        "49M",
        "-f",
        "bestaudio",
        "-o",
        out_tpl,
    ]
    if cookies:
        cmd.extend(["--cookies", str(cookies)])
    cmd.extend(["--", url])

    try:
        rc, _, stderr = await run_cmd(cmd, timeout=30)
    except DownloadError as exc:
        logger.info("TikTok audio fallback timed out for %s: %s", url, exc)
        return []

    if rc != 0:
        logger.info(
            "TikTok audio fallback failed (rc=%s) for %s: %s",
            rc,
            url,
            stderr.strip()[-300:],
        )
        return []

    items: list[MediaItem] = []
    for file in sorted(out_dir.rglob("*")):
        if not file.is_file():
            continue
        if file.suffix.lower() in AUDIO_EXTS:
            audio_item = await _collect_audio_item(file)
            if audio_item:
                items.append(audio_item)
    return items


async def fetch_media(
    url: str,
    work_dir: Path,
    cookies_dir: str | Path | None,
    max_download_mb: int = 200,
    ffmpeg_threads: int = 2,
) -> FetchResult:
    cookies_path = Path(cookies_dir) if cookies_dir else None
    cookies = select_cookies(url, cookies_path)

    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    is_tiktok = host_matches(host, "tiktok.com")

    prefer_gallery = (is_tiktok and "/photo/" in parsed.path) or (
        (host_matches(host, "instagram.com") or host_matches(host, "instagr.am"))
        and "/p/" in parsed.path
    )

    ytdlp_dir = work_dir / "ytdlp"
    gallery_dir = work_dir / "gallery"
    audio_dir = work_dir / "audio"

    if prefer_gallery:
        result = await _download_via_gallery_dl(
            url, gallery_dir, cookies, ffmpeg_threads=ffmpeg_threads
        )
        if not result.media:
            yt_res = await _download_via_ytdlp(
                url,
                ytdlp_dir,
                cookies,
                max_download_mb=max_download_mb,
                ffmpeg_threads=ffmpeg_threads,
            )
            result.media = yt_res.media
            if not result.audio:
                result.audio = yt_res.audio
    else:
        result = await _download_via_ytdlp(
            url,
            ytdlp_dir,
            cookies,
            max_download_mb=max_download_mb,
            ffmpeg_threads=ffmpeg_threads,
        )
        if not result.media:
            gal_res = await _download_via_gallery_dl(
                url, gallery_dir, cookies, ffmpeg_threads=ffmpeg_threads
            )
            result.media = gal_res.media
            if gal_res.audio:
                result.audio = gal_res.audio

    if not result.media:
        raise DownloadError("Не удалось извлечь медиафайлы по ссылке.")

    has_photos = any(item.kind == "photo" for item in result.media)
    if is_tiktok and has_photos and not result.audio:
        result.audio = await _download_tiktok_audio_fallback(url, audio_dir, cookies)

    return result
