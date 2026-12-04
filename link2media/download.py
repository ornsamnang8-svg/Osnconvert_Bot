"""Download executor and orchestrator with progress tracking and size guards."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import yt_dlp

from .config import Settings
from .convert import (
    check_free_space,
    convert_to_mp3,
    convert_to_mp4,
    extract_thumbnail_jpg,
    probe_file,
)
from .extract import (
    YOUTUBE_FALLBACK_EXTRACTOR_ARGS,
    _build_ydl_opts,
    classify_yt_dlp_error,
    is_retryable_ytdlp_error,
)
from .models import DownloadResult, JobProgress
from .security import ensure_path_within_dir, identify_platform, normalize_media_url, sanitize_filename

logger = logging.getLogger(__name__)


class DownloadAborted(Exception):
    """Raised when download was aborted due to size limit or cancellation."""


def run_download_sync(
    url: str,
    format_selector: str,
    output_template: str,
    temp_dir: Path,
    settings: Settings,
    progress_callback: Optional[Callable[[float], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Path:
    """
    Run yt-dlp download synchronously with progress hook, size limiter,
    and automatic fallback retries on HTTP 403 / YouTube client errors.
    Returns path of downloaded file.
    """
    from urllib.parse import urlparse

    target_url = normalize_media_url(url)
    platform = identify_platform(urlparse(target_url).hostname or "")
    is_audio_only = format_selector.strip().startswith("bestaudio")

    # Build ordered attempt plans: default first, then YouTube fallback clients + progressive fallback
    attempts: list[tuple[str, Optional[Dict[str, Any]]]] = [(format_selector, None)]
    if platform == "YouTube":
        for ext_args in YOUTUBE_FALLBACK_EXTRACTOR_ARGS:
            attempts.append((format_selector, {"extractor_args": ext_args}))
        # Final fallback: relaxed format selector (progressive/HLS avoids some SABR/DASH 403s)
        fallback_fmt = "bestaudio/best" if is_audio_only else "best[height<=720][ext=mp4]/best[ext=mp4]/best"
        attempts.append((fallback_fmt, {"extractor_args": YOUTUBE_FALLBACK_EXTRACTOR_ARGS[0]}))
    else:
        fallback_fmt = "bestaudio/best" if is_audio_only else "best[ext=mp4]/best"
        if fallback_fmt != format_selector:
            attempts.append((fallback_fmt, None))

    last_download_err: Optional[Exception] = None

    for idx, (fmt_sel, extra_opts) in enumerate(attempts):
        downloaded_file: Optional[Path] = None

        def _hook(d: Dict[str, Any]) -> None:
            nonlocal downloaded_file
            if cancel_check and cancel_check():
                raise DownloadAborted("Cancelled by user")

            # Disk space check
            if not check_free_space(temp_dir, settings.min_free_disk_bytes):
                raise DownloadAborted("Server disk space low")

            status = d.get("status")
            if status == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes") or 0

                # Guard against exceeding max download bytes
                if downloaded > settings.max_download_bytes:
                    raise DownloadAborted(
                        f"Download exceeded size budget ({downloaded} > {settings.max_download_bytes})"
                    )

                if total > 0 and progress_callback:
                    pct = round((downloaded / total) * 100, 1)
                    progress_callback(pct)

            elif status == "finished":
                fn = d.get("filename")
                if fn:
                    downloaded_file = Path(fn)
                    if progress_callback:
                        progress_callback(100.0)

        def _pp_hook(d: Dict[str, Any]) -> None:
            nonlocal downloaded_file
            if d.get("status") == "finished":
                info_dict = d.get("info_dict") or {}
                fp = info_dict.get("filepath") or d.get("filepath")
                if fp:
                    downloaded_file = Path(fp)

        custom: Dict[str, Any] = {
            "format": fmt_sel,
            "outtmpl": output_template,
            "max_filesize": settings.max_download_bytes,
            "progress_hooks": [_hook],
            "postprocessor_hooks": [_pp_hook],
            "overwrites": True,
            "updatetime": False,
        }
        if extra_opts:
            custom.update(extra_opts)

        ydl_opts = _build_ydl_opts(settings, custom)

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                ydl.download([target_url])
        except DownloadAborted:
            raise
        except yt_dlp.utils.DownloadError as exc:
            last_download_err = exc
            msg = str(exc)
            logger.warning(
                "yt-dlp download attempt %d/%d failed for %s: %s",
                idx + 1,
                len(attempts),
                target_url,
                msg,
            )
            # Clean any leftover partial files before retrying
            for leftover in temp_dir.iterdir():
                if leftover.is_file():
                    try:
                        leftover.unlink(missing_ok=True)
                    except OSError:
                        pass
            if idx + 1 < len(attempts) and is_retryable_ytdlp_error(msg):
                continue
            raise

        if not downloaded_file or not downloaded_file.exists():
            # Search temp_dir for any downloaded media file if filename wasn't captured in hook
            files = [
                p
                for p in temp_dir.iterdir()
                if p.is_file() and not p.name.endswith((".part", ".ytdl", ".tmp"))
            ]
            if files:
                files.sort(key=lambda p: p.stat().st_size, reverse=True)
                downloaded_file = files[0]
            else:
                if idx + 1 < len(attempts):
                    logger.warning("Attempt %d/%d produced no file, retrying...", idx + 1, len(attempts))
                    continue
                raise FileNotFoundError("Downloaded file could not be located in temp directory.")

        return ensure_path_within_dir(downloaded_file, temp_dir)

    assert last_download_err is not None
    raise last_download_err


async def execute_download_job(
    url: str,
    target_type: str,  # "video" or "audio"
    target_option: Any,  # VideoQualityOption or AudioOption
    title: str,
    uploader: Optional[str],
    settings: Settings,
    job_id: str,
    progress_queue: asyncio.Queue[JobProgress],
    cancel_event: asyncio.Event,
) -> DownloadResult:
    """
    Execute full download, conversion, and validation pipeline.
    """
    safe_job_id = sanitize_filename(job_id, max_length=32)
    job_dir = settings.temp_dir / f"job_{safe_job_id}"
    job_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(job_dir, 0o700)
        except OSError:
            pass

    clean_title = sanitize_filename(title)
    output_tmpl = str(job_dir / f"{clean_title}.%(ext)s")

    last_pct = 0.0

    def _on_progress(pct: float) -> None:
        nonlocal last_pct
        if abs(pct - last_pct) >= 5.0 or pct >= 100.0:
            last_pct = pct
            try:
                progress_queue.put_nowait(
                    JobProgress(stage="downloading", percent=pct)
                )
            except Exception:
                pass

    try:
        # Pre-check disk space
        if not check_free_space(job_dir, settings.min_free_disk_bytes):
            return DownloadResult(
                success=False,
                error_key="err_disk_full",
                temp_dir=job_dir,
            )

        await progress_queue.put(JobProgress(stage="downloading", percent=0.0))

        if target_type == "video":
            selector = getattr(target_option, "format_selector", "bestvideo+bestaudio/best")
        else:
            selector = "bestaudio/best"

        # Run yt-dlp in thread with timeout guard
        try:
            raw_downloaded = await asyncio.wait_for(
                asyncio.to_thread(
                    run_download_sync,
                    url=url,
                    format_selector=selector,
                    output_template=output_tmpl,
                    temp_dir=job_dir,
                    settings=settings,
                    progress_callback=_on_progress,
                    cancel_check=cancel_event.is_set,
                ),
                timeout=settings.download_timeout,
            )
        except asyncio.TimeoutError:
            cancel_event.set()
            logger.warning("Download job %s timed out after %ds for %s", job_id, settings.download_timeout, url)
            return DownloadResult(
                success=False,
                error_key="err_timeout",
                error_detail=f"Download timed out after {settings.download_timeout}s",
                temp_dir=job_dir,
            )

        if cancel_event.is_set():
            return DownloadResult(
                success=False,
                error_key="cancelled",
                temp_dir=job_dir,
            )

        # Stage: Converting
        await progress_queue.put(JobProgress(stage="converting"))

        final_path: Path
        duration: Optional[int] = None
        width: Optional[int] = None
        height: Optional[int] = None
        thumb_path: Optional[Path] = None

        if target_type == "video":
            final_path = job_dir / f"{clean_title}_final.mp4"
            conv_ok, conv_err = await convert_to_mp4(
                ffmpeg_bin=settings.ffmpeg_path,
                ffprobe_bin=settings.ffprobe_path,
                input_file=raw_downloaded,
                output_file=final_path,
                timeout_seconds=settings.convert_timeout,
                cancel_event=cancel_event,
            )
            if not conv_ok:
                logger.error("FFmpeg mp4 conversion error: %s", conv_err)
                return DownloadResult(
                    success=False,
                    error_key="err_internal",
                    error_detail=conv_err,
                    temp_dir=job_dir,
                )

            # Inspect dimensions & duration
            probe_info = await probe_file(settings.ffprobe_path, final_path)
            streams = probe_info.get("streams", [])
            v_s = next((s for s in streams if s.get("codec_type") == "video"), {})
            width = v_s.get("width")
            height = v_s.get("height")
            fmt = probe_info.get("format", {})
            try:
                duration = int(float(fmt.get("duration", 0)))
            except (ValueError, TypeError):
                duration = None

            # Generate thumbnail
            cand_thumb = job_dir / "thumb.jpg"
            if await extract_thumbnail_jpg(settings.ffmpeg_path, final_path, cand_thumb):
                thumb_path = cand_thumb

        else:
            # Audio (MP3)
            final_path = job_dir / f"{clean_title}.mp3"
            bitrate = getattr(target_option, "bitrate_kbps", 128)
            conv_ok, conv_err = await convert_to_mp3(
                ffmpeg_bin=settings.ffmpeg_path,
                input_file=raw_downloaded,
                output_file=final_path,
                bitrate_kbps=bitrate,
                title=clean_title,
                artist=uploader,
                timeout_seconds=settings.convert_timeout,
                cancel_event=cancel_event,
            )
            if not conv_ok:
                logger.error("FFmpeg mp3 conversion error: %s", conv_err)
                return DownloadResult(
                    success=False,
                    error_key="err_internal",
                    error_detail=conv_err,
                    temp_dir=job_dir,
                )

            probe_info = await probe_file(settings.ffprobe_path, final_path)
            fmt = probe_info.get("format", {})
            try:
                duration = int(float(fmt.get("duration", 0)))
            except (ValueError, TypeError):
                duration = None

        # Verify final file exists and check file size
        if not final_path.exists():
            return DownloadResult(
                success=False,
                error_key="err_internal",
                temp_dir=job_dir,
            )

        file_size = final_path.stat().st_size
        if file_size > settings.max_upload_bytes:
            mb = file_size / 1_000_000
            max_mb = settings.max_upload_bytes / 1_000_000
            return DownloadResult(
                success=False,
                error_key="err_too_large",
                error_detail=f"File is {mb:.1f} MB (limit is {max_mb:.0f} MB)",
                file_size_bytes=file_size,
                temp_dir=job_dir,
            )

        return DownloadResult(
            success=True,
            file_path=final_path,
            file_type=target_type,
            title=title,
            duration_seconds=duration,
            width=width,
            height=height,
            thumbnail_path=thumb_path,
            file_size_bytes=file_size,
            temp_dir=job_dir,
        )

    except DownloadAborted as exc:
        msg = str(exc)
        if "Cancelled" in msg:
            return DownloadResult(success=False, error_key="cancelled", temp_dir=job_dir)
        if "size budget" in msg:
            return DownloadResult(success=False, error_key="err_too_large", temp_dir=job_dir)
        if "disk space" in msg:
            return DownloadResult(success=False, error_key="err_disk_full", temp_dir=job_dir)
        return DownloadResult(success=False, error_key="err_internal", error_detail=msg, temp_dir=job_dir)

    except yt_dlp.utils.DownloadError as exc:
        msg = str(exc)
        key = classify_yt_dlp_error(msg)
        logger.warning("Download job %s failed for %s (%s): %s", job_id, url, key, msg)
        return DownloadResult(success=False, error_key=key, error_detail=msg, temp_dir=job_dir)

    except Exception as exc:
        logger.exception("Unexpected error in download job: %s", exc)
        return DownloadResult(success=False, error_key="err_internal", error_detail=str(exc), temp_dir=job_dir)
