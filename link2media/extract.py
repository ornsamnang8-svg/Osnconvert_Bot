"""Media metadata extraction using yt-dlp."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile
from typing import Any, Dict, List, Optional, Tuple

import yt_dlp


from urllib.parse import urlparse

from .config import Settings
from .models import AudioOption, MediaInfo, VideoQualityOption
from .security import normalize_media_url, validate_url

logger = logging.getLogger(__name__)

STANDARD_HEIGHT_TIERS = [1080, 720, 480, 360, 240, 144]

# Strict yt-dlp extractor allowlist: ONLY approved video platforms (NEVER 'generic' HTML scraper!)
ALLOWED_YTDLP_EXTRACTORS: List[str] = [
    r"(?i)^youtube.*",
    r"(?i)^tiktok.*",
    r"(?i)^vm\.tiktok$",
    r"(?i)^facebook.*",
    r"(?i)^instagram.*",
    r"(?i)^twitter.*",
]

# Meta short/share links whose initial HTTP redirect is resolved via yt-dlp's generic bridge
# before handing off to the real facebook/instagram extractor (verified post-extraction).
_META_REDIRECT_HOSTS = {"fb.watch", "www.fb.watch", "instagr.am"}
_APPROVED_EXTRACTOR_PREFIXES = ("youtube", "tiktok", "vm.tiktok", "facebook", "instagram", "twitter")


def _needs_meta_redirect_bridge(url: str) -> bool:
    """Return True only for Facebook /share/, fb.watch, or instagr.am redirect URLs."""
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        if host in _META_REDIRECT_HOSTS:
            return True
        if (host == "facebook.com" or host.endswith(".facebook.com")) and "/share/" in parsed.path.lower():
            return True
    except Exception:
        pass
    return False


def _is_approved_extractor(extractor_name: str) -> bool:
    name = (extractor_name or "").lower().strip()
    return any(name.startswith(prefix) for prefix in _APPROVED_EXTRACTOR_PREFIXES)

# Fallback YouTube extractor_args profiles when default client gets 403/bot-blocked on cloud IPs
YOUTUBE_FALLBACK_EXTRACTOR_ARGS: List[Dict[str, Any]] = [
    {"youtube": {"player_client": ["android_vr", "tv", "web_safari"]}},
    {"youtube": {"player_client": ["ios", "mweb", "tv_embedded"]}},
]


def is_retryable_ytdlp_error(error_msg: str) -> bool:
    """Return True if a yt-dlp error may succeed with a fallback client or format."""
    msg = error_msg.lower()
    return any(
        k in msg
        for k in (
            "403",
            "forbidden",
            "sign in",
            "not a bot",
            "confirm you",
            "requested format",
            "unable to extract",
            "http error 400",
            "http error 5",
            "empty",
            "connection",
            "timeout",
            "remote end closed",
        )
    )


def classify_yt_dlp_error(error_msg: str) -> str:
    """Map yt-dlp raw error strings to i18n error keys."""
    msg = error_msg.lower()
    if any(
        k in msg
        for k in (
            "login",
            "sign in",
            "private video",
            "requires authentication",
            "account",
            "not a bot",
            "cookies",
            "age-restricted",
            "confirm your age",
        )
    ):
        return "err_login_required"
    if any(k in msg for k in ("http error 403", "403: forbidden", "forbidden")):
        return "err_blocked"
    if any(k in msg for k in ("unavailable", "deleted", "not found", "does not exist", "removed")):
        return "err_unavailable"
    if any(k in msg for k in ("geo", "country", "region", "not available in")):
        return "err_geo_restricted"
    if any(k in msg for k in ("drm", "protected", "copyright")):
        return "err_drm"
    if any(k in msg for k in ("live stream", "is a live", "premieres in", "live event")):
        return "err_live"
    if any(k in msg for k in ("playlist",)):
        return "err_playlist"
    if any(k in msg for k in ("rate-limit", "too many requests", "http error 429")):
        return "err_rate_limited"
    if any(k in msg for k in ("connection", "timeout", "network", "remote end closed")):
        return "err_network"
    return "err_unsupported"


def _estimate_video_size(
    fmt: Dict[str, Any],
    duration: Optional[int],
    best_audio_fmt: Optional[Dict[str, Any]] = None,
) -> Optional[int]:
    """Estimate file size in bytes for a video format."""
    # Direct filesize
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    if size and size > 0:
        if fmt.get("acodec") == "none" and best_audio_fmt:
            a_size = best_audio_fmt.get("filesize") or best_audio_fmt.get("filesize_approx")
            if a_size:
                return size + a_size
            if duration and best_audio_fmt.get("abr"):
                return size + int((best_audio_fmt["abr"] * 1000 / 8) * duration)
        return size

    # Bitrate based calculation
    if duration and duration > 0:
        tbr = fmt.get("tbr")
        if tbr and tbr > 0:
            return int((tbr * 1000 / 8) * duration)
        vbr = fmt.get("vbr") or 0
        abr = fmt.get("abr") or (best_audio_fmt.get("abr") if best_audio_fmt else 128) or 128
        if vbr > 0:
            return int(((vbr + abr) * 1000 / 8) * duration)

    return None


def _build_ydl_opts(settings: Optional[Settings], custom_opts: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Create default safe yt-dlp options dictionary with strict extractor/protocol controls."""
    opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "no_color": True,
        "noplaylist": True,
        "extract_flat": False,
        "enable_file_urls": False,
        "allow_playlist_files": False,
        "allowed_extractors": list(ALLOWED_YTDLP_EXTRACTORS),
        "socket_timeout": 20,
        "retries": 3,
        "fragment_retries": 3,
        "extractor_retries": 2,
    }

    if settings is not None:
        opts["cachedir"] = str(settings.cache_dir)
        if settings.ytdlp_force_ipv4:
            # Force IPv4 egress (critical on Railway where ipv6EgressEnabled=false)
            opts["source_address"] = "0.0.0.0"
        if settings.deno_path:
            opts["js_runtimes"] = {"deno": {"path": settings.deno_path}}
        if settings.ffmpeg_path:
            opts["ffmpeg_location"] = settings.ffmpeg_path
        if settings.ytdlp_proxy:
            opts["proxy"] = settings.ytdlp_proxy
        if settings.ytdlp_cookies_file and os.path.isfile(settings.ytdlp_cookies_file):
            opts["cookiefile"] = settings.ytdlp_cookies_file
    else:
        opts["source_address"] = "0.0.0.0"

    if custom_opts:
        opts.update(custom_opts)
    return opts


def _extract_sync(url: str, platform: str, settings: Settings) -> Tuple[Optional[MediaInfo], Optional[str], Optional[str]]:
    """Synchronous extraction worker run inside thread pool."""
    target_url = normalize_media_url(url)
    attempt_extras: List[Optional[Dict[str, Any]]] = [None]
    if platform == "YouTube":
        for ext_args in YOUTUBE_FALLBACK_EXTRACTOR_ARGS:
            attempt_extras.append({"extractor_args": ext_args})

    info: Optional[Dict[str, Any]] = None
    last_error_msg = ""
    use_meta_bridge = _needs_meta_redirect_bridge(target_url)

    for idx, extra in enumerate(attempt_extras):
        merged_extra = dict(extra) if extra else {}
        if use_meta_bridge:
            merged_extra["allowed_extractors"] = list(ALLOWED_YTDLP_EXTRACTORS) + [r"(?i)^generic$"]
        ydl_opts = _build_ydl_opts(settings, merged_extra or None)
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(target_url, download=False)
            break
        except yt_dlp.utils.DownloadError as exc:
            last_error_msg = str(exc)
            logger.warning(
                "yt-dlp extraction attempt %d/%d failed for %s: %s",
                idx + 1,
                len(attempt_extras),
                target_url,
                last_error_msg,
            )
            if idx + 1 < len(attempt_extras) and is_retryable_ytdlp_error(last_error_msg):
                continue
            key = classify_yt_dlp_error(last_error_msg)
            return None, key, last_error_msg
        except Exception as exc:
            logger.exception("Unexpected error in yt-dlp extraction: %s", exc)
            return None, "err_internal", str(exc)

    if not info:
        logger.warning("yt-dlp returned empty info for %s", target_url)
        return None, "err_unsupported", "No info returned"

    # Reject playlist/multi-entry
    if info.get("_type") == "playlist" or (info.get("entries") and len(info.get("entries", [])) > 1):
        logger.info("Rejected multi-entry playlist URL: %s", target_url)
        return None, "err_playlist", "Link contains multiple videos / playlist"

    # In case a single-entry playlist wraps the video
    if info.get("entries") and len(info["entries"]) == 1:
        info = info["entries"][0]

    # Security verification: ensure resolved extractor is strictly one of the 5 approved platforms
    # (never 'generic'!) and resolved webpage_url passes full SSRF & platform validation.
    resolved_extractor = str(info.get("extractor") or info.get("extractor_key") or "")
    if resolved_extractor and not _is_approved_extractor(resolved_extractor):
        logger.warning("[SECURITY] Blocked unapproved resolved extractor '%s' for %s", resolved_extractor, target_url)
        return None, "blocked_destination", f"Disallowed extractor: {resolved_extractor}"

    resolved_webpage_url = str(info.get("webpage_url") or target_url)
    if resolved_webpage_url != target_url:
        wp_ok, _, wp_err = validate_url(resolved_webpage_url)
        if not wp_ok:
            logger.warning(
                "[SECURITY] Blocked unsafe resolved webpage_url '%s' (%s)",
                resolved_webpage_url,
                wp_err,
            )
            return None, "blocked_destination", f"Unsafe resolved URL: {wp_err}"

    # Reject actively live or upcoming streams, but allow finished archived VODs (was_live=True)
    is_live = bool(
        info.get("is_live")
        or info.get("live_status") in ("is_live", "is_upcoming", "post_live")
    )
    if is_live:
        logger.info("Rejected active live stream URL: %s (live_status=%s)", target_url, info.get("live_status"))
        return None, "err_live", "Live stream detected"

    # Check duration limit
    duration_val = info.get("duration")
    duration: Optional[int] = (
        int(round(float(duration_val)))
        if (duration_val is not None and duration_val > 0)
        else None
    )
    if duration and duration > settings.max_duration_seconds:
        logger.info("Rejected too-long video (%ds > %ds): %s", duration, settings.max_duration_seconds, target_url)
        return None, "err_too_long", f"Duration {duration}s > {settings.max_duration_seconds}s"

    raw_formats = info.get("formats") or []
    title = (info.get("title") or "video").strip()
    uploader = info.get("uploader") or info.get("channel")
    thumbnail = info.get("thumbnail")

    # Analyze audio availability
    has_audio = False
    best_audio_fmt: Optional[Dict[str, Any]] = None
    best_audio_bitrate: Optional[int] = None

    for f in raw_formats:
        acodec = f.get("acodec")
        if acodec and acodec != "none":
            has_audio = True
            abr = f.get("abr") or 0
            if not best_audio_fmt or abr > (best_audio_fmt.get("abr") or 0):
                best_audio_fmt = f
                if abr > 0:
                    best_audio_bitrate = int(abr)

    # Analyze video formats and tiers up to 1080p
    video_formats = [f for f in raw_formats if f.get("vcodec") and f.get("vcodec") != "none"]
    if not video_formats and not raw_formats:
        logger.warning("No downloadable formats found for %s", target_url)
        return None, "err_no_formats", "No formats found"

    # Collect available heights
    available_heights = set()
    for f in video_formats:
        h = f.get("height")
        if h and isinstance(h, int) and h > 0:
            available_heights.add(h)

    # Filter and construct video options
    video_options: List[VideoQualityOption] = []
    # If no heights reported (e.g. some direct mp4s or specific extractors), offer standard "Best"
    if not available_heights:
        # Single best quality option
        est_size = None
        if raw_formats:
            est_size = _estimate_video_size(raw_formats[-1], duration, best_audio_fmt)
        video_options.append(
            VideoQualityOption(
                height=720,
                label="Normal Quality",
                format_selector="bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
                estimated_size_bytes=est_size,
                has_audio=has_audio,
                is_oversized=bool(est_size and est_size > settings.max_upload_bytes),
            )
        )
    else:
        # Determine which standard tiers are supported (never upscale beyond source max height)
        max_source_h = max(available_heights)
        # We cap at 1080p as per requirements
        capped_max_h = min(1080, max_source_h)

        matched_tiers = [tier for tier in STANDARD_HEIGHT_TIERS if tier <= capped_max_h]
        # Always include the highest available if not already in standard tiers
        if capped_max_h not in matched_tiers:
            matched_tiers.insert(0, capped_max_h)
            matched_tiers.sort(reverse=True)

        for tier in matched_tiers:
            # Pick format with height <= tier
            # Label
            if tier >= 1080:
                label = "1080p FHD"
            elif tier >= 720:
                label = "720p HD"
            elif tier >= 480:
                label = "480p SD"
            elif tier >= 360:
                label = "360p"
            else:
                label = f"{tier}p"

            selector = (
                f"bestvideo[height<={tier}][ext=mp4]+bestaudio[ext=m4a]/"
                f"bestvideo[height<={tier}]+bestaudio/"
                f"best[height<={tier}][ext=mp4]/"
                f"best[height<={tier}]/best"
            )

            # Find matching format for size estimation
            candidate_f = None
            for f in sorted(video_formats, key=lambda x: x.get("height") or 0, reverse=True):
                if (f.get("height") or 0) <= tier:
                    candidate_f = f
                    break
            if not candidate_f and video_formats:
                candidate_f = video_formats[0]

            est_size = _estimate_video_size(candidate_f, duration, best_audio_fmt) if candidate_f else None
            is_oversized = bool(est_size and est_size > settings.max_upload_bytes)

            video_options.append(
                VideoQualityOption(
                    height=tier,
                    label=label,
                    format_selector=selector,
                    estimated_size_bytes=est_size,
                    has_audio=has_audio,
                    is_oversized=is_oversized,
                )
            )

    # Audio options: 128 kbps and 192 kbps
    audio_options: List[AudioOption] = []
    if has_audio:
        for bitrate in (128, 192):
            est_audio_size = int((bitrate * 1000 / 8) * duration) if (duration and duration > 0) else None
            audio_options.append(
                AudioOption(
                    bitrate_kbps=bitrate,
                    estimated_size_bytes=est_audio_size,
                )
            )

    # Use canonical validated webpage_url when resolved via Meta redirect bridge
    # so subsequent download & transcript jobs use the native extractor without generic!
    canonical_url = resolved_webpage_url if use_meta_bridge else target_url

    media_info = MediaInfo(
        url=canonical_url,
        platform=platform,
        title=title,
        uploader=uploader,
        duration_seconds=duration,
        thumbnail_url=thumbnail,
        has_audio=has_audio,
        is_live=False,
        is_playlist=False,
        source_audio_bitrate_kbps=best_audio_bitrate,
        video_qualities=video_options,
        audio_options=audio_options,
        webpage_url=resolved_webpage_url,
        description=info.get("description"),
    )
    return media_info, None, None


async def extract_media_info(
    url: str,
    platform: str,
    settings: Settings,
) -> Tuple[Optional[MediaInfo], Optional[str], Optional[str]]:
    """
    Extract video metadata with timeout guard.
    Returns: (MediaInfo, error_key, error_detail)
    """
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_extract_sync, url, platform, settings),
            timeout=settings.extract_timeout,
        )
    except asyncio.TimeoutError:
        logger.warning("Metadata extraction timed out for %s", url)
        return None, "err_timeout", f"Timeout after {settings.extract_timeout}s"
    except Exception as exc:
        logger.exception("Error extracting metadata for %s: %s", url, exc)
        return None, "err_internal", str(exc)


def _extract_transcript_sync(url: str, settings: Optional[Settings] = None) -> Optional[str]:
    """Download and clean subtitles/closed captions for a video URL."""
    target_url = normalize_media_url(url)
    with tempfile.TemporaryDirectory() as tmpdir:
        base_opts = _build_ydl_opts(settings, {"skip_download": True})
        with yt_dlp.YoutubeDL(base_opts) as ydl:
            try:
                info = ydl.extract_info(target_url, download=False)
            except Exception as exc:
                logger.warning("Failed to extract info for transcript from %s: %s", target_url, exc)
                return None

        if not info:
            return None

        subs = info.get("subtitles") or {}
        auto_subs = info.get("automatic_captions") or {}
        all_langs = list(subs.keys()) + list(auto_subs.keys())
        if not all_langs:
            return None

        # Prioritize khmer, english, or first available language
        target_lang = None
        for lang in ("km", "en", "en-US", "en-GB", "orig"):
            if lang in all_langs:
                target_lang = lang
                break
        if not target_lang:
            target_lang = all_langs[0]

        opts = _build_ydl_opts(
            settings,
            {
                "skip_download": True,
                "writesubtitles": True,
                "writeautomaticsub": True,
                "subtitleslangs": [target_lang],
                "outtmpl": os.path.join(tmpdir, "%(id)s.%(ext)s"),
            },
        )
        with yt_dlp.YoutubeDL(opts) as ydl:
            try:
                ydl.download([target_url])
            except Exception as exc:
                logger.warning("Error downloading subtitle for %s: %s", target_url, exc)

        files = [f for f in os.listdir(tmpdir) if f.endswith((".vtt", ".srt", ".ttml"))]
        if not files:
            return None

        with open(os.path.join(tmpdir, files[0]), "r", encoding="utf-8", errors="replace") as s:
            content = s.read()

        lines: List[str] = []
        for l in content.splitlines():
            l = l.strip()
            if not l or l.startswith(("WEBVTT", "Kind:", "Language:", "NOTE")) or "-->" in l:
                continue
            cleaned = re.sub(r"<[^>]+>", "", l).strip()
            if cleaned and (not lines or lines[-1] != cleaned):
                lines.append(cleaned)

        transcript = " ".join(lines).strip()
        return transcript or None


def extract_audio_for_transcription_sync(url: str, settings: Optional[Settings] = None) -> Optional[bytes]:
    """Download low-bitrate compressed audio stream for AI transcription."""
    target_url = normalize_media_url(url)
    ffmpeg_bin = (settings.ffmpeg_path if settings and settings.ffmpeg_path else "ffmpeg")
    with tempfile.TemporaryDirectory() as tmpdir:
        attempt_extras: List[Optional[Dict[str, Any]]] = [None]
        for ext_args in YOUTUBE_FALLBACK_EXTRACTOR_ARGS:
            attempt_extras.append({"extractor_args": ext_args})

        downloaded_ok = False
        for idx, extra in enumerate(attempt_extras):
            custom: Dict[str, Any] = {
                "format": "ba/b",
                "max_filesize": 50_000_000,
                "outtmpl": os.path.join(tmpdir, "audio.%(ext)s"),
                "postprocessors": [{
                    "key": "FFmpegExtractAudio",
                    "preferredcodec": "mp3",
                    "preferredquality": "32",
                }],
                "postprocessor_args": [
                    "-ar", "16000",
                    "-ac", "1",
                ],
            }
            if extra:
                custom.update(extra)
            opts = _build_ydl_opts(settings, custom)
            with yt_dlp.YoutubeDL(opts) as ydl:
                try:
                    ydl.download([target_url])
                    downloaded_ok = True
                    break
                except Exception as exc:
                    msg = str(exc)
                    logger.warning(
                        "Failed to download audio for transcription (attempt %d/%d) from %s: %s",
                        idx + 1,
                        len(attempt_extras),
                        target_url,
                        msg,
                    )
                    if not is_retryable_ytdlp_error(msg):
                        break

        if not downloaded_ok:
            return None

        files = [f for f in os.listdir(tmpdir) if f.endswith(".mp3")]
        if not files:
            return None

        target = os.path.join(tmpdir, files[0])
        # If audio exceeds 18MB, downsample to 16k mono and trim up to 90 minutes
        if os.path.getsize(target) > 18_000_000:
            logger.info("Audio file exceeds 18MB, optimizing for AI transcription...")
            compressed_target = os.path.join(tmpdir, "audio_compressed.mp3")
            try:
                import subprocess
                subprocess.run(
                    [
                        ffmpeg_bin, "-nostdin", "-hide_banner", "-y",
                        "-protocol_whitelist", "file,pipe",
                        "-i", target, "-t", "5400", "-ar", "16000", "-ac", "1", "-b:a", "16k",
                        compressed_target,
                    ],
                    check=True,
                    capture_output=True,
                    timeout=120,
                )
                if os.path.exists(compressed_target) and os.path.getsize(compressed_target) <= 18_000_000:
                    target = compressed_target
            except Exception as exc:
                logger.warning("Failed to optimize large audio: %s", exc)

        if os.path.getsize(target) > 18_000_000:
            logger.warning("Audio file too large for inline AI transcription (%d bytes)", os.path.getsize(target))
            return None

        with open(target, "rb") as f:
            return f.read()


async def extract_video_transcript(
    url: str,
    api_key: Optional[str] = None,
    timeout: int = 180,
    settings: Optional[Settings] = None,
) -> Optional[str]:
    """Asynchronously extract video spoken transcript from subtitles or via AI audio transcription."""
    # 1. Try subtitles first (fastest, supports any video length including 10+ hours)
    try:
        transcript = await asyncio.wait_for(
            asyncio.to_thread(_extract_transcript_sync, url, settings),
            timeout=25,
        )
        if transcript:
            return transcript
    except Exception as exc:
        logger.warning("Subtitles extraction failed for %s: %s", url, exc)

    # 2. Fallback: extract compressed audio and transcribe using Gemini audio API
    if api_key:
        try:
            audio_bytes = await asyncio.wait_for(
                asyncio.to_thread(extract_audio_for_transcription_sync, url, settings),
                timeout=120,
            )
            if audio_bytes:
                from .ai_service import transcribe_audio_bytes
                return await transcribe_audio_bytes(audio_bytes, api_key, timeout_seconds=120)
        except Exception as exc:
            logger.warning("Audio transcription fallback failed for %s: %s", url, exc)

    return None


