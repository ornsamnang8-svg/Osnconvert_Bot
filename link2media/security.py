"""URL validation, SSRF defense, and sanitization utilities."""

from __future__ import annotations

import asyncio
import html
import ipaddress
import logging
import re
import secrets
import socket
import time
from pathlib import Path
from typing import Iterable, Optional, Tuple
from urllib.parse import urljoin, urlparse, urlunparse

import aiohttp

logger = logging.getLogger(__name__)

MAX_URL_LENGTH = 2048

# Generic shorteners that can point to ANY external/internal URL and MUST resolve
# to an approved non-shortener video platform before yt-dlp is allowed to touch them.
GENERIC_SHORTENER_DOMAINS: set[str] = {
    "t.co",
    "fb.me",
    "fb.gg",
}

# Hosts where we actively inspect HTTP 3xx redirect chains hop-by-hop for SSRF defense.
REDIRECT_INSPECT_DOMAINS: set[str] = {
    "t.co",
    "fb.me",
    "fb.gg",
    "fb.watch",
    "www.fb.watch",
    "vm.tiktok.com",
    "vt.tiktok.com",
    "instagr.am",
    "youtu.be",
    "www.youtu.be",
}

BLOCKED_INTERNAL_SUFFIXES: tuple[str, ...] = (
    ".internal",
    ".local",
    ".localhost",
    ".lan",
    ".home",
    ".arpa",
)

# Secret-redaction regex patterns for logs & exception messages
_TELEGRAM_TOKEN_RE = re.compile(r"\b\d{5,16}:[A-Za-z0-9_-]{30,}\b")
_GOOGLE_API_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z_-]{25,}\b")
_QUERY_KEY_RE = re.compile(r"([?&](?:key|api_key|token|access_token|secret)=)[^&\s'\"]+", re.IGNORECASE)
_URL_CREDS_RE = re.compile(r"(https?|socks5h?)://([^:@/\s]+):([^@/\s]+)@", re.IGNORECASE)
_SAFE_HTML_TAG_RE = re.compile(r"&lt;(/?)(b|i|code)&gt;", re.IGNORECASE)

# Regexp to extract URLs from text
URL_REGEX = re.compile(
    r"""(?i)\b((?:https?://)(?:[^\s<>"'{}|\\^`\[\]]+))""",
    re.VERBOSE,
)

# Explicit allowed domain suffixes for targeted platforms
# Subdomains like www., m., vm., vt., mobile. will be matched properly
PLATFORM_DOMAINS: dict[str, set[str]] = {
    "YouTube": {
        "youtube.com",
        "youtu.be",
        "www.youtu.be",
        "m.youtube.com",
        "music.youtube.com",
        "www.youtube.com",
        "shorts.youtube.com",
        "youtube-nocookie.com",
        "www.youtube-nocookie.com",
    },
    "TikTok": {
        "tiktok.com",
        "www.tiktok.com",
        "vm.tiktok.com",
        "vt.tiktok.com",
        "m.tiktok.com",
        "t.tiktok.com",
    },
    "Facebook": {
        "facebook.com",
        "www.facebook.com",
        "m.facebook.com",
        "web.facebook.com",
        "mbasic.facebook.com",
        "touch.facebook.com",
        "business.facebook.com",
        "fb.watch",
        "www.fb.watch",
        "fb.com",
        "www.fb.com",
        "m.fb.com",
        "fb.me",
        "fb.gg",
    },
    "Instagram": {
        "instagram.com",
        "www.instagram.com",
        "m.instagram.com",
        "instagr.am",
        "ddinstagram.com",
        "www.ddinstagram.com",
        "kkinstagram.com",
        "www.kkinstagram.com",
    },
    "X/Twitter": {
        "twitter.com",
        "www.twitter.com",
        "mobile.twitter.com",
        "m.twitter.com",
        "x.com",
        "www.x.com",
        "mobile.x.com",
        "t.co",
        "fxtwitter.com",
        "www.fxtwitter.com",
        "vxtwitter.com",
        "www.vxtwitter.com",
        "fixupx.com",
        "www.fixupx.com",
        "fixvx.com",
    },
}

# Embed-wrapper domains that should be normalized back to canonical domains for yt-dlp
EMBED_HOST_REWRITES: dict[str, str] = {
    "fxtwitter.com": "x.com",
    "www.fxtwitter.com": "x.com",
    "vxtwitter.com": "x.com",
    "www.vxtwitter.com": "x.com",
    "fixupx.com": "x.com",
    "www.fixupx.com": "x.com",
    "fixvx.com": "x.com",
    "ddinstagram.com": "instagram.com",
    "www.ddinstagram.com": "instagram.com",
    "kkinstagram.com": "instagram.com",
    "www.kkinstagram.com": "instagram.com",
}

# Dangerous IP networks (Private, loopback, link-local, cloud metadata, etc.)
BLOCKED_IP_NETWORKS = [
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),  # Carrier-grade NAT
    ipaddress.ip_network("127.0.0.0/8"),  # Loopback
    ipaddress.ip_network("169.254.0.0/16"),  # Link-local & AWS/GCP/Azure metadata (169.254.169.254)
    ipaddress.ip_network("172.16.0.0/12"),  # Private
    ipaddress.ip_network("192.0.0.0/24"),  # IETF Protocol Assignments
    ipaddress.ip_network("192.0.2.0/24"),  # TEST-NET-1
    ipaddress.ip_network("192.88.99.0/24"),  # 6to4 Relay Anycast
    ipaddress.ip_network("192.168.0.0/16"),  # Private
    ipaddress.ip_network("198.18.0.0/15"),  # Network benchmark
    ipaddress.ip_network("198.51.100.0/24"),  # TEST-NET-2
    ipaddress.ip_network("203.0.113.0/24"),  # TEST-NET-3
    ipaddress.ip_network("224.0.0.0/4"),  # Multicast
    ipaddress.ip_network("240.0.0.0/4"),  # Reserved
    ipaddress.ip_network("255.255.255.255/32"),  # Broadcast
    # IPv6
    ipaddress.ip_network("::1/128"),  # Loopback
    ipaddress.ip_network("::/128"),  # Unspecified
    ipaddress.ip_network("100::/64"),  # Discard prefix
    ipaddress.ip_network("2001:db8::/32"),  # Documentation
    ipaddress.ip_network("fc00::/7"),  # Unique local
    ipaddress.ip_network("fe80::/10"),  # Link-local
    ipaddress.ip_network("ff00::/8"),  # Multicast
]


def normalize_media_url(url: str) -> str:
    """Normalize embed-fixer domains back to their canonical platform host for yt-dlp."""
    try:
        parsed = urlparse(url.strip())
        host = (parsed.hostname or "").lower()
        target_host = EMBED_HOST_REWRITES.get(host)
        if not target_host:
            return url.strip()
        netloc = target_host
        if parsed.port:
            netloc = f"{target_host}:{parsed.port}"
        return urlunparse(parsed._replace(netloc=netloc))
    except Exception:
        return url.strip()


def extract_urls(text: str) -> list[str]:
    """Find all HTTP/HTTPS URLs in text, stripping trailing punctuation."""
    matches = URL_REGEX.findall(text)
    clean_urls: list[str] = []
    for match in matches:
        url = match.strip()
        # Clean trailing brackets or punctuation often added in chat
        url = re.sub(r"[.,;:!?)\]>]+$", "", url)
        if url:
            clean_urls.append(url)
    return clean_urls


def is_ip_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Check if an IP address belongs to any blocked or non-public network."""
    # Unwrap IPv4-mapped IPv6 addresses (e.g. ::ffff:8.8.8.8) so public IPv4s
    # are not falsely rejected while private mapped IPv4s remain blocked.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return is_ip_blocked(ip.ipv4_mapped)

    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True
    for network in BLOCKED_IP_NETWORKS:
        if ip in network:
            return True
    return False


def validate_hostname_ssrf(hostname: str) -> bool:
    """
    Resolve hostname and verify that NONE of the resolved IP addresses
    belong to private, loopback, link-local, or cloud metadata ranges.
    Retries once on transient DNS errors and falls back to IPv4 if needed.
    """
    clean_host = hostname.strip().strip("[]")
    if not clean_host:
        return False

    # Check if host is direct IP literal
    try:
        ip = ipaddress.ip_address(clean_host)
        allowed = not is_ip_blocked(ip)
        if not allowed:
            logger.warning("SSRF blocked direct IP literal: %s", clean_host)
        return allowed
    except ValueError:
        pass

    # Resolve via DNS (retry once on transient DNS hiccup, with IPv4 fallback)
    addr_info = None
    last_exc: Optional[Exception] = None
    for family in (socket.AF_UNSPEC, socket.AF_INET):
        for attempt in range(2):
            try:
                addr_info = socket.getaddrinfo(
                    clean_host, None, family=family, type=socket.SOCK_STREAM
                )
                if addr_info:
                    break
            except (socket.gaierror, socket.herror, OSError) as exc:
                last_exc = exc
                if attempt == 0:
                    time.sleep(0.2)
        if addr_info:
            break

    if not addr_info:
        logger.warning("SSRF DNS resolution failed for %s: %s", clean_host, last_exc)
        return False

    for entry in addr_info:
        sockaddr = entry[4]
        ip_str = sockaddr[0]
        ip = ipaddress.ip_address(ip_str)
        if is_ip_blocked(ip):
            logger.warning("SSRF blocked hostname %s resolving to %s", clean_host, ip_str)
            return False
    return True


def identify_platform(hostname: str) -> Optional[str]:
    """Match hostname against approved platform domains."""
    host = hostname.lower().strip()
    for platform, domains in PLATFORM_DOMAINS.items():
        for d in domains:
            if host == d or host.endswith("." + d):
                return platform
    return None


def validate_url(url: str) -> Tuple[bool, Optional[str], Optional[str]]:
    """
    Validate URL structure, approved platform, and SSRF security.
    Defends against oversized URLs, parser differentials (backslashes/control chars),
    embedded credentials, non-standard ports, internal domains, and private IPs.
    Returns: (is_valid, platform_name_or_none, error_key_or_none)
    """
    raw = (url or "").strip()
    if not raw or len(raw) > MAX_URL_LENGTH:
        return False, None, "invalid_url"

    # Reject ASCII control chars, embedded whitespace, or backslashes (parser differential attack)
    if "\\" in raw or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in raw):
        logger.warning("[SECURITY] Rejected malformed URL with control chars/backslash")
        return False, None, "invalid_url"

    try:
        parsed = urlparse(raw)
    except Exception:
        return False, None, "invalid_url"

    if parsed.scheme.lower() not in ("http", "https"):
        return False, None, "invalid_url"

    # Disallow userinfo credentials (e.g. https://user:pass@youtube.com)
    if parsed.username is not None or parsed.password is not None:
        logger.warning("[SECURITY] Rejected URL containing embedded credentials")
        return False, None, "invalid_url"

    # Disallow non-standard ports (prevents probing internal services like :6379, :5432, :8080)
    try:
        port = parsed.port
    except ValueError:
        return False, None, "invalid_url"
    if port not in (None, 80, 443):
        logger.warning("[SECURITY] Rejected URL with non-standard port: %s", port)
        return False, None, "blocked_destination"

    hostname = (parsed.hostname or "").lower().rstrip(".")
    if not hostname:
        return False, None, "invalid_url"

    # Explicitly reject internal network hostnames
    if hostname == "localhost" or hostname.endswith(BLOCKED_INTERNAL_SUFFIXES):
        logger.warning("[SECURITY] Rejected internal hostname: %s", hostname)
        return False, None, "blocked_destination"

    platform = identify_platform(hostname)
    if not platform:
        return False, None, "unsupported_platform"

    # Fast path: check for obvious playlist/channel/live links where possible
    path = parsed.path.lower()
    query = parsed.query.lower()

    if platform == "YouTube":
        # Disallow playlist directly if it is purely a playlist URL (/playlist?list=...)
        if "/playlist" in path and "list=" in query:
            return False, platform, "err_playlist"
        if path.startswith(("/channel/", "/c/", "/user/")):
            return False, platform, "unsupported_link"

    # SSRF DNS Check
    if not validate_hostname_ssrf(hostname):
        return False, platform, "blocked_destination"

    return True, platform, None


async def validate_url_redirects(
    url: str,
    *,
    max_hops: int = 6,
    timeout_seconds: float = 8.0,
) -> Tuple[bool, Optional[str], Optional[str], str]:
    """
    Follow HTTP 3xx redirects hop-by-hop with allow_redirects=False to defeat
    redirect-based SSRF (e.g. a t.co link redirecting to 169.254.169.254 or *.railway.internal).

    Returns: (is_safe, platform, error_key, final_url)
    """
    current_url = url.strip()
    parsed0 = urlparse(current_url)
    start_host = (parsed0.hostname or "").lower().rstrip(".")
    start_platform = identify_platform(start_host)

    # Only probe shorteners & redirector hosts (avoids extra latency on direct URLs)
    needs_probe = start_host in REDIRECT_INSPECT_DOMAINS or "/share/" in parsed0.path.lower()
    if not needs_probe:
        return True, start_platform, None, current_url

    is_generic_shortener = start_host in GENERIC_SHORTENER_DOMAINS
    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    }

    connector = aiohttp.TCPConnector(family=socket.AF_INET)
    current_platform = start_platform
    resolved_any_hop = False

    try:
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            for _ in range(max_hops):
                try:
                    async with session.get(
                        current_url,
                        headers=headers,
                        allow_redirects=False,
                    ) as resp:
                        if resp.status in (301, 302, 303, 307, 308):
                            location = resp.headers.get("Location")
                            if not location:
                                break
                            next_url = urljoin(current_url, location.strip())
                            ok, next_platform, err_key = await asyncio.to_thread(validate_url, next_url)
                            if not ok:
                                logger.warning(
                                    "[SECURITY] Blocked unsafe redirect from %s -> %s (%s)",
                                    start_host,
                                    urlparse(next_url).hostname or "invalid",
                                    err_key,
                                )
                                return False, None, "blocked_destination", url
                            current_url = next_url
                            current_platform = next_platform
                            resolved_any_hop = True
                            continue
                        break
                except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    logger.warning("Redirect check network error for %s: %s", start_host, exc)
                    if is_generic_shortener:
                        return False, None, "blocked_destination", url
                    return True, start_platform, None, url
    except Exception as exc:
        logger.warning("Redirect inspection failed for %s: %s", start_host, exc)
        if is_generic_shortener:
            return False, None, "blocked_destination", url
        return True, start_platform, None, url

    final_host = (urlparse(current_url).hostname or "").lower().rstrip(".")
    # Generic shorteners (e.g. t.co, fb.me) MUST resolve to an approved non-shortener video host
    if is_generic_shortener and (not resolved_any_hop or final_host in GENERIC_SHORTENER_DOMAINS):
        logger.warning("[SECURITY] Generic shortener %s did not resolve to an approved video host", start_host)
        return False, None, "blocked_destination", url

    # Return original URL for Facebook/TikTok share URLs (yt-dlp handles them best),
    # and resolved safe URL for generic shorteners like t.co to avoid TOCTOU redirect swaps.
    safe_target = current_url if is_generic_shortener else url
    return True, current_platform or start_platform, None, safe_target


def generate_secure_id(nbytes: int = 9) -> str:
    """Generate a cryptographically secure URL-safe ID (72-bit entropy, 12 chars)."""
    return secrets.token_urlsafe(nbytes)


def ensure_path_within_dir(target: Path, base_dir: Path) -> Path:
    """Resolve target and guarantee it resides strictly inside base_dir (anti path-traversal)."""
    resolved_base = base_dir.resolve()
    resolved_target = target.resolve()
    if not resolved_target.is_relative_to(resolved_base):
        raise ValueError(f"Path escapes allowed directory: {resolved_target}")
    return resolved_target


def sanitize_telegram_html(text: str) -> str:
    """
    Escape untrusted text for Telegram HTML parse_mode while allowing ONLY
    balanced, attribute-free <b>, <i>, and <code> tags.
    Prevents HTML injection, phishing <a href=...> injection, and entity parse crashes.
    """
    escaped = html.escape(text, quote=False)

    # Restore only safe attribute-free tags while maintaining a balanced stack
    stack: list[str] = []
    out_parts: list[str] = []
    pos = 0

    for match in _SAFE_HTML_TAG_RE.finditer(escaped):
        out_parts.append(escaped[pos:match.start()])
        is_close = bool(match.group(1))
        tag = match.group(2).lower()
        if not is_close:
            stack.append(tag)
            out_parts.append(f"<{tag}>")
        else:
            if stack and stack[-1] == tag:
                stack.pop()
                out_parts.append(f"</{tag}>")
            else:
                # Unmatched closing tag stays escaped
                out_parts.append(match.group(0))
        pos = match.end()

    out_parts.append(escaped[pos:])
    # Auto-close any unclosed tags in reverse order so Telegram never rejects the message
    while stack:
        out_parts.append(f"</{stack.pop()}>")

    return "".join(out_parts)


_HTML_TOKEN_RE = re.compile(r"<(/?)(b|i|code)>|&[a-zA-Z0-9#]+;", re.IGNORECASE)


def split_telegram_html(text: str, max_len: int = 3900) -> list[str]:
    """
    Split Telegram HTML cleanly into chunks <= max_len without breaking HTML tags
    or entities, automatically closing open tags at chunk ends and reopening them.
    """
    if not text:
        return []
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    remaining = text
    carry_stack: list[str] = []

    while remaining:
        prefix = "".join(f"<{tag}>" for tag in carry_stack)
        # Reserve generous space for prefix and potential closing tags
        budget = max(200, max_len - len(prefix) - 32)
        if len(remaining) <= budget:
            chunk_body = remaining
            remaining = ""
        else:
            split_idx = remaining.rfind("\n\n", 0, budget)
            if split_idx == -1 or split_idx < budget // 3:
                split_idx = remaining.rfind("\n", 0, budget)
            if split_idx == -1 or split_idx < budget // 3:
                split_idx = remaining.rfind(" ", 0, budget)
            if split_idx == -1 or split_idx == 0:
                split_idx = budget

            # Avoid splitting inside an HTML tag (<...>) or entity (&...;)
            last_lt = remaining.rfind("<", 0, split_idx)
            last_gt = remaining.rfind(">", 0, split_idx)
            if last_lt > last_gt:
                split_idx = last_lt
            last_amp = remaining.rfind("&", max(0, split_idx - 12), split_idx)
            last_semi = remaining.rfind(";", max(0, split_idx - 12), split_idx)
            if last_amp > last_semi:
                split_idx = last_amp
            if split_idx <= 0:
                split_idx = budget

            chunk_body = remaining[:split_idx].rstrip()
            remaining = remaining[split_idx:].lstrip()

        # Track tag stack across chunk_body starting from carry_stack
        stack = list(carry_stack)
        for m in _HTML_TOKEN_RE.finditer(chunk_body):
            tag = m.group(2)
            if not tag:
                continue  # HTML entity
            tag_lower = tag.lower()
            is_close = bool(m.group(1))
            if not is_close:
                stack.append(tag_lower)
            elif stack and stack[-1] == tag_lower:
                stack.pop()

        closing = "".join(f"</{tag}>" for tag in reversed(stack))
        full_chunk = f"{prefix}{chunk_body}{closing}".strip()
        if full_chunk:
            chunks.append(full_chunk)
        carry_stack = stack

    return chunks


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub tokens, API keys, and embedded credentials from log lines or error strings."""
    if not text:
        return text
    redacted = text
    for secret in extra_secrets:
        if secret and len(secret) >= 6:
            redacted = redacted.replace(secret, "[REDACTED]")
    redacted = _TELEGRAM_TOKEN_RE.sub("[REDACTED_BOT_TOKEN]", redacted)
    redacted = _GOOGLE_API_KEY_RE.sub("[REDACTED_API_KEY]", redacted)
    redacted = _QUERY_KEY_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _URL_CREDS_RE.sub(r"\1://[REDACTED]@", redacted)
    return redacted


class SecretRedactingFilter(logging.Filter):
    """Logging filter that redacts secrets from all log messages, args, and tracebacks."""

    def __init__(self, secrets_to_mask: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets: tuple[str, ...] = tuple(s for s in secrets_to_mask if s and len(s) >= 6)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            # Format message safely first so args containing secrets are also scrubbed
            if record.args:
                rendered = record.getMessage()
                record.msg = redact_secrets(rendered, self._secrets)
                record.args = ()
            elif isinstance(record.msg, str):
                record.msg = redact_secrets(record.msg, self._secrets)

            if record.exc_text:
                record.exc_text = redact_secrets(record.exc_text, self._secrets)
        except Exception:
            pass
        return True


def sanitize_filename(name: str, max_length: int = 80) -> str:
    """Sanitize title or filename for safe local disk storage."""
    # Strip null bytes and control chars
    clean = re.sub(r"[\x00-\x1f\x7f-\x9f]", "", name)
    # Replace dangerous filesystem characters
    clean = re.sub(r'[<>:"/\\|?*]', "_", clean)
    # Collapse consecutive spaces/underscores
    clean = re.sub(r"[\s_]+", "_", clean).strip("._ ")
    if not clean or clean in (".", ".."):
        clean = "media"
    if len(clean) > max_length:
        clean = clean[:max_length].rstrip("._ ")
    return clean
