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


_NON_SPEECH_CUE_RE = re.compile(r"\[[^\]]*\]|\([^)]*\)")


def _clean_subtitle_content(content: str) -> str:
    """Parse VTT/SRT/TTML subtitle text cleanly, removing cue indices, timestamps, tags, and rolling duplicates."""
    raw_lines = content.splitlines()
    lines: List[str] = []
    for idx, raw_line in enumerate(raw_lines):
        line = raw_line.strip()
        next_line = raw_lines[idx + 1].strip() if idx + 1 < len(raw_lines) else ""
        if (
            not line
            or (line.isdigit() and "-->" in next_line)
            or line.startswith(("WEBVTT", "Kind:", "Language:", "NOTE", "STYLE", "REGION"))
            or "-->" in line
        ):
            continue
        cleaned = re.sub(r"<[^>]+>", "", line).strip()
        if not cleaned or (cleaned.isdigit() and "-->" in next_line):
            continue
        if lines:
            prev = lines[-1]
            if prev == cleaned:
                continue
            # YouTube VTT auto-captions frequently repeat previous cue prefixes as rolling lines
            if cleaned.startswith(prev) and len(cleaned) > len(prev):
                lines[-1] = cleaned
                continue
        lines.append(cleaned)

    return re.sub(r"\s{2,}", " ", " ".join(lines)).strip()


def _pick_subtitle_language(
    subs: Dict[str, Any],
    auto_subs: Dict[str, Any],
    orig_lang: Optional[str] = None,
) -> Optional[str]:
    """
    Choose the highest-fidelity subtitle language without preferring broken
    machine auto-translated 'km' captions over original spoken captions.
    """
    manual_keys = [k for k in subs.keys() if k and k.lower() != "live_chat"]
    if manual_keys:
        prefs = [k for k in (orig_lang, "km", "en", "en-US", "en-GB") if k]
        for pref in prefs:
            if pref in manual_keys:
                return pref
        return manual_keys[0]

    auto_keys = list(auto_subs.keys())
    if not auto_keys:
        return None

    # Prefer original spoken track keys (e.g. 'en-orig', 'th-orig', or video's own language)
    orig_candidates = [k for k in auto_keys if k.lower().endswith("-orig") or k.lower() == "orig"]
    if orig_candidates:
        return orig_candidates[0]
    if orig_lang and orig_lang in auto_keys:
        return orig_lang

    for pref in ("en", "en-US", "en-GB", "en-orig"):
        if pref in auto_keys:
            return pref
    return auto_keys[0]


def _is_usable_transcript(transcript: Optional[str], duration_seconds: Optional[int] = None) -> bool:
    """Verify extracted subtitles contain meaningful dialogue rather than music tags or tiny fragments."""
    if not transcript:
        return False
    speech_only = _NON_SPEECH_CUE_RE.sub("", transcript)
    alpha_chars = sum(1 for ch in speech_only if ch.isalpha())
    if alpha_chars < 20:
        return False
    # Suspiciously short subtitle on longer videos (e.g. partial 1-line overlay) should trigger full audio transcription
    if duration_seconds and duration_seconds >= 25 and alpha_chars < 40:
        return False
    return True


def _extract_transcript_sync(url: str, settings: Optional[Settings] = None) -> Optional[str]:
    """Download and clean subtitles/closed captions for a video URL."""
    target_url = normalize_media_url(url)
    use_meta_bridge = _needs_meta_redirect_bridge(target_url)
    with tempfile.TemporaryDirectory() as tmpdir:
        extra_base: Dict[str, Any] = {"skip_download": True}
        if use_meta_bridge:
            extra_base["allowed_extractors"] = list(ALLOWED_YTDLP_EXTRACTORS) + [r"(?i)^generic$"]
        base_opts = _build_ydl_opts(settings, extra_base)

        info: Optional[Dict[str, Any]] = None
        for idx, ext_args in enumerate([None] + YOUTUBE_FALLBACK_EXTRACTOR_ARGS):
            attempt_opts = dict(base_opts)
            if ext_args:
                attempt_opts["extractor_args"] = ext_args
            with yt_dlp.YoutubeDL(attempt_opts) as ydl:
                try:
                    info = ydl.extract_info(target_url, download=False)
                    break
                except Exception as exc:
                    msg = str(exc)
                    logger.warning("Failed to extract info for transcript from %s: %s", target_url, msg)
                    if idx < len(YOUTUBE_FALLBACK_EXTRACTOR_ARGS) and is_retryable_ytdlp_error(msg):
                        continue
                    return None

        if not info:
            return None
        if info.get("entries") and len(info["entries"]) == 1:
            info = info["entries"][0]

        resolved_url = str(info.get("webpage_url") or target_url)
        subs = info.get("subtitles") or {}
        auto_subs = info.get("automatic_captions") or {}
        orig_lang = info.get("language")
        duration_val = info.get("duration")
        duration_sec = int(round(float(duration_val))) if duration_val else None

        target_lang = _pick_subtitle_language(subs, auto_subs, orig_lang)
        if not target_lang:
            return None

        dl_custom: Dict[str, Any] = {
            "skip_download": True,
            "writesubtitles": True,
            "writeautomaticsub": True,
            "subtitleslangs": [target_lang],
            "outtmpl": os.path.join(tmpdir, "%(id)s.%(ext)s"),
        }
        if use_meta_bridge:
            dl_custom["allowed_extractors"] = list(ALLOWED_YTDLP_EXTRACTORS) + [r"(?i)^generic$"]
        opts = _build_ydl_opts(settings, dl_custom)

        with yt_dlp.YoutubeDL(opts) as ydl:
            try:
                ydl.download([resolved_url])
            except Exception as exc:
                logger.warning("Error downloading subtitle for %s: %s", resolved_url, exc)

        files = [f for f in os.listdir(tmpdir) if f.endswith((".vtt", ".srt", ".ttml"))]
        if not files:
            return None

        with open(os.path.join(tmpdir, files[0]), "r", encoding="utf-8", errors="replace") as s:
            content = s.read()

        transcript = _clean_subtitle_content(content)
        if not _is_usable_transcript(transcript, duration_sec):
            logger.info(
                "Subtitle track '%s' for %s too sparse (%d chars for %ss video); ignoring for audio fallback",
                target_lang,
                target_url,
                len(transcript),
                duration_sec,
            )
            return None
        return transcript


def _download_audio_mp3_to_dir(url: str, tmpdir: str, settings: Optional[Settings] = None) -> Optional[str]:
    """Download best available audio stream (allowing progressive MP4 fallback up to 200MB) as mono MP3."""
    target_url = normalize_media_url(url)
    use_meta_bridge = _needs_meta_redirect_bridge(target_url)
    attempt_extras: List[Optional[Dict[str, Any]]] = [None]
    for ext_args in YOUTUBE_FALLBACK_EXTRACTOR_ARGS:
        attempt_extras.append({"extractor_args": ext_args})

    downloaded_ok = False
    max_dl = settings.max_download_bytes if settings else 200_000_000
    for idx, extra in enumerate(attempt_extras):
        custom: Dict[str, Any] = {
            "format": "ba[filesize<=?150M]/ba/b[filesize<=?200M]/b",
            "max_filesize": max_dl,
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
        if use_meta_bridge:
            custom["allowed_extractors"] = list(ALLOWED_YTDLP_EXTRACTORS) + [r"(?i)^generic$"]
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
    return os.path.join(tmpdir, files[0])


def extract_audio_chunks_for_transcription_sync(
    url: str,
    settings: Optional[Settings] = None,
    chunk_seconds: int = 480,
    max_chunks: int = 12,
) -> List[bytes]:
    """
    Download audio stream and split long audio into ordered <=8-minute MP3 chunks
    so Gemini transcribes every spoken sentence faithfully without skipping the middle or end.
    """
    import subprocess

    ffmpeg_bin = (settings.ffmpeg_path if settings and settings.ffmpeg_path else "ffmpeg")
    with tempfile.TemporaryDirectory() as tmpdir:
        target = _download_audio_mp3_to_dir(url, tmpdir, settings)
        if not target or not os.path.exists(target):
            return []

        file_size = os.path.getsize(target)
        # 8 minutes of 32kbps mono MP3 is ~1.92 MB; segment if file exceeds 2.2 MB
        if file_size > 2_200_000:
            chunk_pattern = os.path.join(tmpdir, "chunk_%03d.mp3")
            try:
                subprocess.run(
                    [
                        ffmpeg_bin, "-nostdin", "-hide_banner", "-y",
                        "-protocol_whitelist", "file,pipe",
                        "-i", target,
                        "-f", "segment", "-segment_time", str(chunk_seconds),
                        "-ar", "16000", "-ac", "1", "-b:a", "24k",
                        chunk_pattern,
                    ],
                    check=True,
                    capture_output=True,
                    timeout=180,
                )
                chunk_files = sorted(
                    os.path.join(tmpdir, f)
                    for f in os.listdir(tmpdir)
                    if f.startswith("chunk_") and f.endswith(".mp3")
                )[:max_chunks]
                chunks: List[bytes] = []
                for cf in chunk_files:
                    if os.path.getsize(cf) <= 18_000_000:
                        with open(cf, "rb") as f:
                            chunks.append(f.read())
                if chunks:
                    return chunks
            except Exception as exc:
                logger.warning("Failed to segment long audio for transcription: %s", exc)

        # Fallback: single audio chunk (compressing to 16k if >18 MB)
        if file_size > 18_000_000:
            compressed_target = os.path.join(tmpdir, "audio_compressed.mp3")
            try:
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
            return []

        with open(target, "rb") as f:
            return [f.read()]


def extract_audio_for_transcription_sync(url: str, settings: Optional[Settings] = None) -> Optional[bytes]:
    """Download compressed audio stream (first chunk if segmented) for AI transcription."""
    chunks = extract_audio_chunks_for_transcription_sync(url, settings=settings, max_chunks=1)
    return chunks[0] if chunks else None


def extract_video_frames_for_ocr_sync(
    url: str,
    settings: Optional[Settings] = None,
    duration_seconds: Optional[int] = None,
    max_frames: int = 10,
) -> List[bytes]:
    """
    Visual fallback: download a lightweight preview video and extract evenly spaced
    JPEG keyframes for reading on-screen story text when audio contains no speech.
    """
    import subprocess

    target_url = normalize_media_url(url)
    use_meta_bridge = _needs_meta_redirect_bridge(target_url)
    ffmpeg_bin = (settings.ffmpeg_path if settings and settings.ffmpeg_path else "ffmpeg")

    with tempfile.TemporaryDirectory() as tmpdir:
        custom: Dict[str, Any] = {
            "format": "best[height<=480][filesize<=?25M]/worstvideo[filesize<=?25M]/best[filesize<=?25M]/b",
            "max_filesize": 30_000_000,
            "outtmpl": os.path.join(tmpdir, "clip.%(ext)s"),
        }
        if use_meta_bridge:
            custom["allowed_extractors"] = list(ALLOWED_YTDLP_EXTRACTORS) + [r"(?i)^generic$"]
        opts = _build_ydl_opts(settings, custom)

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.download([target_url])
        except Exception as exc:
            logger.warning("Visual OCR video download skipped for %s: %s", target_url, exc)
            return []

        video_files = [
            os.path.join(tmpdir, f)
            for f in os.listdir(tmpdir)
            if not f.endswith((".part", ".ytdl", ".tmp", ".jpg"))
        ]
        if not video_files:
            return []

        video_path = video_files[0]
        dur = max(1, duration_seconds or 30)
        fps_expr = f"{max_frames}/{dur}" if dur > max_frames else "1"
        frame_pattern = os.path.join(tmpdir, "frame_%02d.jpg")

        try:
            subprocess.run(
                [
                    ffmpeg_bin, "-nostdin", "-hide_banner", "-y",
                    "-protocol_whitelist", "file,pipe",
                    "-i", video_path,
                    "-vf", f"fps={fps_expr},scale='min(640,iw)':-2",
                    "-frames:v", str(max_frames),
                    "-q:v", "4",
                    frame_pattern,
                ],
                check=True,
                capture_output=True,
                timeout=60,
            )
        except Exception as exc:
            logger.warning("Failed to extract keyframes for visual OCR: %s", exc)
            return []

        frame_paths = sorted(
            os.path.join(tmpdir, f)
            for f in os.listdir(tmpdir)
            if f.startswith("frame_") and f.endswith(".jpg")
        )[:max_frames]
        frames: List[bytes] = []
        for fp in frame_paths:
            if os.path.getsize(fp) <= 1_500_000:
                with open(fp, "rb") as f:
                    frames.append(f.read())
        return frames


async def extract_video_transcript(
    url: str,
    api_key: Optional[str] = None,
    timeout: int = 300,
    settings: Optional[Settings] = None,
    duration_seconds: Optional[int] = None,
) -> Optional[str]:
    """Asynchronously extract full video story via subtitles, chunked audio transcription, or visual frame OCR."""
    # 1. Try manual/original subtitles first (fastest, supports multi-hour videos)
    try:
        transcript = await asyncio.wait_for(
            asyncio.to_thread(_extract_transcript_sync, url, settings),
            timeout=30,
        )
        if transcript:
            return transcript
    except Exception as exc:
        logger.warning("Subtitles extraction failed for %s: %s", url, exc)

    # 2. Fallback: extract ordered audio chunks and transcribe via Gemini audio API
    if api_key:
        try:
            audio_chunks = await asyncio.wait_for(
                asyncio.to_thread(extract_audio_chunks_for_transcription_sync, url, settings),
                timeout=150,
            )
            if audio_chunks:
                from .ai_service import transcribe_audio_chunks
                audio_text = await transcribe_audio_chunks(audio_chunks, api_key, timeout_per_chunk=120)
                if audio_text:
                    cleaned_speech = _NON_SPEECH_CUE_RE.sub("", audio_text)
                    if sum(1 for ch in cleaned_speech if ch.isalpha()) >= 4:
                        return audio_text
        except Exception as exc:
            logger.warning("Audio transcription fallback failed for %s: %s", url, exc)

        # 3. Last-resort visual/OCR fallback for silent or music-only Reels/Shorts with on-screen text
        if not duration_seconds or duration_seconds <= 180:
            try:
                frames = await asyncio.wait_for(
                    asyncio.to_thread(
                        extract_video_frames_for_ocr_sync,
                        url,
                        settings,
                        duration_seconds,
                    ),
                    timeout=90,
                )
                if frames:
                    from .ai_service import transcribe_video_frames
                    return await transcribe_video_frames(frames, api_key, timeout_seconds=90)
            except Exception as exc:
                logger.warning("Visual frame OCR fallback failed for %s: %s", url, exc)

    return None


