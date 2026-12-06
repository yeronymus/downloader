import asyncio
import json
import logging
import os
import signal
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

logger = logging.getLogger("media-bot.media")

TELEGRAM_MAX_VIDEO_BYTES = 49 * 1024 * 1024  # 49 MB margin for multipart headers
TELEGRAM_MAX_PHOTO_BYTES = 9_500_000  # Telegram photo limit is 10 MB
TELEGRAM_MAX_PHOTO_DIM_SUM = 9800  # Telegram requires width + height <= 10000
TELEGRAM_MAX_AUDIO_BYTES = 49 * 1024 * 1024

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".avif", ".heic", ".heif"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".m4v"}
AUDIO_EXTS = {".mp3", ".m4a", ".ogg", ".opus", ".aac"}

_NEEDS_TRANSCODE_EXTS = {".webp", ".avif", ".heic", ".heif"}


class DownloadError(Exception):
    pass


@dataclass
class MediaItem:
    file_path: Path
    kind: str  # "video" | "photo" | "audio"
    width: int | None = None
    height: int | None = None
    duration: int | None = None
    title: str | None = None
    performer: str | None = None


async def run_cmd(cmd: list[str], timeout: int = 90) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=(os.name != "nt"),
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        if os.name != "nt":
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                proc.kill()
        else:
            proc.kill()
        await proc.wait()
        raise DownloadError("Таймаут обработки медиа.")
    return (
        proc.returncode or 0,
        stdout.decode("utf-8", errors="replace"),
        stderr.decode("utf-8", errors="replace"),
    )


def _extract_rotation(stream: dict) -> int:
    tags = stream.get("tags") or {}
    raw_rot = tags.get("rotate")
    if raw_rot is not None:
        try:
            return int(float(raw_rot))
        except (TypeError, ValueError):
            pass

    for side_data in stream.get("side_data_list") or []:
        if "rotation" in side_data:
            try:
                return int(float(side_data["rotation"]))
            except (TypeError, ValueError):
                pass
    return 0


async def probe_media(file_path: Path) -> dict:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "--",
        str(file_path),
    ]
    try:
        rc, stdout, _ = await run_cmd(cmd, timeout=15)
    except DownloadError:
        return {}
    if rc != 0 or not stdout.strip():
        return {}

    try:
        data = json.loads(stdout)
    except json.JSONDecodeError:
        return {}

    result: dict = {}
    streams = data.get("streams") or []
    fmt = data.get("format") or {}

    for stream in streams:
        if stream.get("codec_type") == "video":
            width = stream.get("width")
            height = stream.get("height")
            if isinstance(width, int) and isinstance(height, int):
                rotation = abs(_extract_rotation(stream)) % 360
                if rotation in (90, 270):
                    width, height = height, width
                result["width"] = width
                result["height"] = height
            if "duration" in stream and "duration" not in result:
                try:
                    result["duration"] = int(round(float(stream["duration"])))
                except (TypeError, ValueError):
                    pass
            break

    if "duration" not in result and "duration" in fmt:
        try:
            result["duration"] = int(round(float(fmt["duration"])))
        except (TypeError, ValueError):
            pass

    tags = fmt.get("tags") or {}
    norm_tags = {str(k).lower(): str(v) for k, v in tags.items() if v is not None}
    if title := norm_tags.get("title"):
        result["title"] = title.strip() or None
    if performer := norm_tags.get("artist") or norm_tags.get("album_artist"):
        result["performer"] = performer.strip() or None

    return result


async def compress_video_if_oversized(video_path: Path, threads: int = 2) -> Path:
    if video_path.stat().st_size <= TELEGRAM_MAX_VIDEO_BYTES:
        return video_path

    compressed = video_path.with_name(f"{video_path.stem}_compressed.mp4")
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(video_path),
        "-c:v",
        "libx264",
        "-crf",
        "28",
        "-preset",
        "veryfast",
        "-threads",
        str(threads),
        "-vf",
        "scale='min(720,iw)':-2",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "128k",
        "-movflags",
        "+faststart",
        str(compressed),
    ]
    rc, _, stderr = await run_cmd(cmd, timeout=180)
    if rc != 0 or not compressed.exists():
        logger.warning(
            "ffmpeg compression failed (rc=%s) for %s: %s",
            rc,
            video_path.name,
            stderr.strip()[-500:],
        )
        compressed.unlink(missing_ok=True)
        raise DownloadError("Ошибка сжатия видео свыше 50 МБ.")

    video_path.unlink(missing_ok=True)
    if compressed.stat().st_size > TELEGRAM_MAX_VIDEO_BYTES:
        compressed.unlink(missing_ok=True)
        raise DownloadError("Файл превышает лимит 50 МБ даже после сжатия.")
    return compressed


def _resize_to_dim_sum(img: Image.Image, max_dim_sum: int) -> Image.Image:
    w, h = img.size
    if w + h <= max_dim_sum:
        return img
    scale = max_dim_sum / (w + h)
    new_w = max(1, int(w * scale))
    new_h = max(1, int(h * scale))
    return img.resize((new_w, new_h), Image.Resampling.LANCZOS)


def _normalize_image_with_pillow(image_path: Path, target_jpg: Path) -> bool:
    ext = image_path.suffix.lower()
    size = image_path.stat().st_size

    with Image.open(image_path) as raw_img:
        img = ImageOps.exif_transpose(raw_img)
        w, h = img.size
        needs_work = (
            ext in _NEEDS_TRANSCODE_EXTS
            or size > TELEGRAM_MAX_PHOTO_BYTES
            or (w + h) > TELEGRAM_MAX_PHOTO_DIM_SUM
        )
        if not needs_work:
            return False

        if img.mode in ("RGBA", "LA") or (
            img.mode == "P" and "transparency" in img.info
        ):
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[3])
            rgb = bg
        elif img.mode != "RGB":
            rgb = img.convert("RGB")
        else:
            rgb = img

        rgb = _resize_to_dim_sum(rgb, TELEGRAM_MAX_PHOTO_DIM_SUM)

        tmp_out = target_jpg.with_name(f".{target_jpg.name}.tmp")
        for quality in (90, 82, 72, 60):
            rgb.save(tmp_out, format="JPEG", quality=quality, optimize=True)
            if tmp_out.stat().st_size <= TELEGRAM_MAX_PHOTO_BYTES:
                os.replace(tmp_out, target_jpg)
                return True

        # Still too large: progressively downscale and retry
        current = rgb
        for _ in range(3):
            cw, ch = current.size
            if cw <= 640 and ch <= 640:
                break
            current = current.resize(
                (max(1, int(cw * 0.75)), max(1, int(ch * 0.75))),
                Image.Resampling.LANCZOS,
            )
            current.save(tmp_out, format="JPEG", quality=72, optimize=True)
            if tmp_out.stat().st_size <= TELEGRAM_MAX_PHOTO_BYTES:
                os.replace(tmp_out, target_jpg)
                return True

        tmp_out.unlink(missing_ok=True)
        raise DownloadError("Фото превышает лимит 10 МБ после сжатия.")


async def normalize_image(image_path: Path) -> Path:
    target_jpg = image_path.with_suffix(".jpg")
    if target_jpg == image_path:
        save_path = image_path.with_name(f"{image_path.stem}_norm.jpg")
    else:
        save_path = target_jpg

    try:
        replaced = await asyncio.to_thread(
            _normalize_image_with_pillow, image_path, save_path
        )
    except (UnidentifiedImageError, OSError):
        # Fallback to ffmpeg for formats like HEIC/AVIF without Pillow plugins
        ffmpeg_jpg = image_path.with_name(f"{image_path.stem}_ff.jpg")
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(image_path),
            "-frames:v",
            "1",
            "-q:v",
            "2",
            str(ffmpeg_jpg),
        ]
        rc, _, stderr = await run_cmd(cmd, timeout=30)
        if rc != 0 or not ffmpeg_jpg.exists():
            ffmpeg_jpg.unlink(missing_ok=True)
            logger.warning(
                "ffmpeg image decode failed for %s: %s",
                image_path.name,
                stderr.strip()[-300:],
            )
            raise DownloadError("Не удалось обработать изображение.")

        image_path.unlink(missing_ok=True)
        final_jpg = image_path.with_suffix(".jpg")
        if final_jpg == ffmpeg_jpg:
            final_jpg = image_path.with_name(f"{image_path.stem}_norm.jpg")
        replaced = await asyncio.to_thread(
            _normalize_image_with_pillow, ffmpeg_jpg, final_jpg
        )
        if replaced:
            ffmpeg_jpg.unlink(missing_ok=True)
            return final_jpg
        return ffmpeg_jpg

    if not replaced:
        return image_path

    image_path.unlink(missing_ok=True)
    if save_path != target_jpg:
        os.replace(save_path, target_jpg)
        return target_jpg
    return save_path


def chunk_media_items(
    items: list[MediaItem], chunk_size: int = 10
) -> list[list[MediaItem]]:
    if not items:
        return []
    if chunk_size < 2:
        raise ValueError("chunk_size must be >= 2")

    chunks = [items[i : i + chunk_size] for i in range(0, len(items), chunk_size)]
    if len(chunks) >= 2 and len(chunks[-1]) == 1:
        # Telegram sendMediaGroup requires 2..10 items; split 10+1 -> 9+2
        last_from_prev = chunks[-2].pop()
        chunks[-1].insert(0, last_from_prev)
    return chunks
