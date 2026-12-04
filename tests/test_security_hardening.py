"""Comprehensive security regression tests covering SSRF, redirects, auth, rate limits, HTML injection, and secret redaction."""

from __future__ import annotations

import ipaddress
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from link2media.ai_service import (
    _call_gemini_generate,
    summarize_in_khmer,
    summarize_media_speech,
    translate_media_segmented,
    translate_to_khmer,
)
from link2media.config import ConfigError, Settings, load_settings
from link2media.extract import ALLOWED_YTDLP_EXTRACTORS, _build_ydl_opts
from link2media.middleware import SecurityMiddleware, SlidingWindowRateLimiter
from link2media.models import MediaInfo, UserSession
from link2media.queue_manager import MAX_STORED_SESSIONS, QueueManager
from link2media.security import (
    SecretRedactingFilter,
    ensure_path_within_dir,
    generate_secure_id,
    is_ip_blocked,
    redact_secrets,
    sanitize_telegram_html,
    validate_url,
    validate_url_redirects,
)


def test_url_hardening_rejects_attack_vectors() -> None:
    # Embedded credentials
    ok, _, err = validate_url("https://admin:secret@www.youtube.com/watch?v=abc")
    assert ok is False and err == "invalid_url"

    # Non-standard ports (internal service probing)
    ok, _, err = validate_url("https://www.youtube.com:8080/watch?v=abc")
    assert ok is False and err == "blocked_destination"

    # Backslash parser confusion
    ok, _, err = validate_url("https://127.0.0.1\\@www.youtube.com/watch?v=abc")
    assert ok is False and err == "invalid_url"

    # Control characters / CRLF injection
    ok, _, err = validate_url("https://www.youtube.com/watch?v=abc\r\nHost: evil.com")
    assert ok is False and err == "invalid_url"

    # Oversized URL
    ok, _, err = validate_url("https://www.youtube.com/watch?v=" + "a" * 3000)
    assert ok is False and err == "invalid_url"

    # Internal hostnames (.internal, .local, localhost)
    for host in ("http://redis.railway.internal", "http://postgres.local", "http://localhost"):
        ok, _, err = validate_url(host)
        assert ok is False and err == "blocked_destination"

    # Railway private IPv6 ULA (fd12::/16) is blocked
    assert is_ip_blocked(ipaddress.ip_address("fd12::10")) is True
    assert is_ip_blocked(ipaddress.ip_address("fd12:df78:9ba5:1::1")) is True


@pytest.mark.asyncio
async def test_redirect_ssrf_blocked_and_legitimate_shortener_allowed() -> None:
    class FakeResp:
        def __init__(self, status: int, location: str | None = None) -> None:
            self.status = status
            self.headers = {"Location": location} if location else {}

        async def __aenter__(self) -> "FakeResp":
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

    class FakeSession:
        def __init__(self, responses: list[FakeResp]) -> None:
            self._responses = list(responses)

        async def __aenter__(self) -> "FakeSession":
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        def get(self, url: str, **kwargs: object) -> FakeResp:
            return self._responses.pop(0)

    # 1. t.co redirecting to cloud metadata IP -> BLOCKED
    with patch("aiohttp.ClientSession", return_value=FakeSession([FakeResp(302, "http://169.254.169.254/latest/meta-data/")])):
        ok, _, err, _ = await validate_url_redirects("https://t.co/evilmeta")
        assert ok is False
        assert err == "blocked_destination"

    # 2. t.co redirecting to Railway internal service -> BLOCKED
    with patch("aiohttp.ClientSession", return_value=FakeSession([FakeResp(301, "http://redis.railway.internal:6379/")])):
        ok, _, err, _ = await validate_url_redirects("https://t.co/evilredis")
        assert ok is False
        assert err == "blocked_destination"

    # 3. t.co redirecting to arbitrary non-approved website -> BLOCKED
    with patch("aiohttp.ClientSession", return_value=FakeSession([FakeResp(302, "https://evil.example.com/phish")])):
        ok, _, err, _ = await validate_url_redirects("https://t.co/evilphish")
        assert ok is False
        assert err == "blocked_destination"

    # 4. t.co that fails to redirect anywhere -> fail-closed BLOCKED
    with patch("aiohttp.ClientSession", return_value=FakeSession([FakeResp(200)])):
        ok, _, err, _ = await validate_url_redirects("https://t.co/noredirect")
        assert ok is False
        assert err == "blocked_destination"

    # 5. Legitimate t.co redirecting to x.com -> ALLOWED and resolves to x.com
    with patch("aiohttp.ClientSession", return_value=FakeSession([FakeResp(302, "https://x.com/user/status/12345"), FakeResp(200)])), \
         patch("link2media.security.validate_hostname_ssrf", return_value=True):
        ok, plat, err, resolved = await validate_url_redirects("https://t.co/goodtweet")
        assert ok is True
        assert plat == "X/Twitter"
        assert err is None
        assert resolved == "https://x.com/user/status/12345"


def test_secret_redaction_and_log_filter() -> None:
    fake_bot_token = "1234567890:ABCdefGhIJKlmNoPQRsTUVwxyZ123456789"
    fake_gemini_key = "AIzaSyD1234567890abcdefGHIJKLMNOPQRS"
    raw = (
        f"Failed calling https://api.telegram.org/bot{fake_bot_token}/getUpdates "
        f"and https://generativelanguage.googleapis.com/v1?key={fake_gemini_key} "
        f"via http://user:mySecretPass@proxy.local:8080"
    )
    cleaned = redact_secrets(raw, (fake_bot_token, fake_gemini_key))
    assert fake_bot_token not in cleaned
    assert fake_gemini_key not in cleaned
    assert "mySecretPass" not in cleaned
    assert "[REDACTED" in cleaned

    # Test logging filter directly
    flt = SecretRedactingFilter([fake_bot_token, fake_gemini_key])
    rec = logging.LogRecord(
        name="test",
        level=logging.ERROR,
        pathname="x.py",
        lineno=1,
        msg="Error with token %s and key %s",
        args=(fake_bot_token, fake_gemini_key),
        exc_info=None,
    )
    rec.exc_text = f"Traceback: key={fake_gemini_key}"
    assert flt.filter(rec) is True
    assert fake_bot_token not in rec.getMessage()
    assert fake_gemini_key not in rec.getMessage()
    assert fake_gemini_key not in (rec.exc_text or "")


@pytest.mark.asyncio
async def test_ai_service_uses_header_not_url_and_hides_raw_exceptions() -> None:
    captured_urls: list[str] = []
    captured_headers: list[dict] = []

    class FakeGeminiResp:
        status = 200

        async def __aenter__(self) -> "FakeGeminiResp":
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def json(self) -> dict:
            return {"candidates": [{"content": {"parts": [{"text": "សួស្តី"}]}}]}

    class FakeSession:
        async def __aenter__(self) -> "FakeSession":
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        def post(self, url: str, json: dict | None = None, headers: dict | None = None) -> FakeGeminiResp:
            captured_urls.append(url)
            captured_headers.append(headers or {})
            return FakeGeminiResp()

    secret_key = "AIzaSyTestSecretKey9876543210abcdef"
    with patch("aiohttp.ClientSession", return_value=FakeSession()):
        res = await _call_gemini_generate("Hello", secret_key)
        assert res == "សួស្តី"

    assert len(captured_urls) == 1
    assert secret_key not in captured_urls[0]
    assert "?key=" not in captured_urls[0]
    assert captured_headers[0].get("x-goog-api-key") == secret_key

    # Verify errors NEVER leak exception strings or keys to users
    with patch("link2media.ai_service._call_gemini_generate", side_effect=RuntimeError(f"leaked {secret_key}")):
        for fn_res in [
            await translate_to_khmer("hello", api_key=secret_key, lang="km"),
            await summarize_in_khmer("hello", api_key=secret_key, lang="km"),
            await translate_media_segmented("t", "d", "s", api_key=secret_key, lang="km"),
            await summarize_media_speech("t", "d", "s", api_key=secret_key, lang="km"),
        ]:
            assert secret_key not in fn_res
            assert "leaked" not in fn_res
            assert "<code>" not in fn_res


def test_sanitize_telegram_html_prevents_injection_and_broken_tags() -> None:
    malicious = (
        '1️⃣ <b>ចំណងជើង</b>\n'
        '<a href="https://phish.evil">Free Money</a> '
        '<script>alert(1)</script> '
        '<i>unclosed italic'
    )
    safe = sanitize_telegram_html(malicious)
    assert "<b>ចំណងជើង</b>" in safe
    assert "<a " not in safe
    assert "<script>" not in safe
    assert "&lt;a href=" in safe
    assert safe.endswith("</i>")


def test_path_traversal_and_secure_id(tmp_path: Path) -> None:
    job_dir = tmp_path / "job_safe"
    job_dir.mkdir()
    inside = job_dir / "video.mp4"
    inside.write_bytes(b"ok")
    assert ensure_path_within_dir(inside, job_dir) == inside.resolve()

    outside = tmp_path / "escape.mp4"
    outside.write_bytes(b"bad")
    with pytest.raises(ValueError):
        ensure_path_within_dir(outside, job_dir)

    ids = {generate_secure_id() for _ in range(50)}
    assert len(ids) == 50
    assert all(len(i) >= 12 and ":" not in i for i in ids)


def test_ytdlp_opts_restrict_extractors_and_disable_file_urls(tmp_path: Path) -> None:
    settings = Settings(
        bot_token="123456789:ABCdefGhIJKlmNoPQRsTUVwxyZ123456789",
        data_dir=tmp_path,
        temp_dir=tmp_path / "tmp",
        db_path=tmp_path / "db.sqlite3",
        cache_dir=tmp_path / "cache",
    )
    opts = _build_ydl_opts(settings)
    assert opts["enable_file_urls"] is False
    assert opts["allow_playlist_files"] is False
    assert opts["allowed_extractors"] == ALLOWED_YTDLP_EXTRACTORS
    assert "generic" not in " ".join(opts["allowed_extractors"]).lower()


def test_invalid_proxy_scheme_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("BOT_TOKEN", "123456789:ABCdefGhIJKlmNoPQRsTUVwxyZ123456789")
    monkeypatch.setenv("YTDLP_PROXY", "file:///etc/passwd")
    with pytest.raises(ConfigError):
        load_settings(env_file=tmp_path / ".empty", require_token=True)


def test_rate_limiter_and_auto_mute() -> None:
    rl = SlidingWindowRateLimiter(max_requests=2, window_seconds=60.0, ai_max_requests=1)
    t0 = 1000.0
    assert rl.check_request(111, now=t0) == (True, "ok")
    assert rl.check_request(111, now=t0 + 1) == (True, "ok")
    # 3 consecutive violations trigger auto-mute
    assert rl.check_request(111, now=t0 + 2) == (False, "user_rate_limit")
    assert rl.check_request(111, now=t0 + 3) == (False, "user_rate_limit")
    assert rl.check_request(111, now=t0 + 4) == (False, "user_rate_limit")
    assert rl.is_muted(111, now=t0 + 5) is True
    assert rl.check_request(111, now=t0 + 5) == (False, "muted")

    # Separate AI rate limit
    assert rl.check_ai_request(222, now=t0) is True
    assert rl.check_ai_request(222, now=t0 + 1) is False


@pytest.mark.asyncio
async def test_security_middleware_blocks_unauthorized_callbacks_and_blocked_users(tmp_path: Path) -> None:
    settings = Settings(
        bot_token="123456789:ABCdefGhIJKlmNoPQRsTUVwxyZ123456789",
        allowed_user_ids=frozenset({100}),
        blocked_user_ids=frozenset({999}),
        data_dir=tmp_path,
        temp_dir=tmp_path / "tmp",
        db_path=tmp_path / "db.sqlite3",
        cache_dir=tmp_path / "cache",
    )
    rl = SlidingWindowRateLimiter(max_requests=5, window_seconds=60.0)
    mw = SecurityMiddleware(settings, rl)
    next_handler = AsyncMock(return_value="handled")

    # Unauthorized CallbackQuery is blocked even without hitting handler
    from aiogram.types import CallbackQuery
    fake_cb = MagicMock(spec=CallbackQuery)
    fake_cb.from_user = SimpleNamespace(id=200)
    fake_cb.answer = AsyncMock()
    res = await mw(next_handler, fake_cb, {})
    assert res is None
    assert next_handler.call_count == 0
    fake_cb.answer.assert_awaited_once()

    # Blocked user is silently dropped
    fake_cb_blocked = MagicMock(spec=CallbackQuery)
    fake_cb_blocked.from_user = SimpleNamespace(id=999)
    fake_cb_blocked.answer = AsyncMock()
    res_b = await mw(next_handler, fake_cb_blocked, {})
    assert res_b is None
    assert fake_cb_blocked.answer.await_count == 0

    # Authorized user passes through
    fake_cb_ok = MagicMock(spec=CallbackQuery)
    fake_cb_ok.from_user = SimpleNamespace(id=100)
    res_ok = await mw(next_handler, fake_cb_ok, {})
    assert res_ok == "handled"
    assert next_handler.call_count == 1


@pytest.mark.asyncio
async def test_session_memory_cap_and_ai_concurrency_lock(tmp_path: Path) -> None:
    settings = Settings(
        bot_token="123456789:ABCdefGhIJKlmNoPQRsTUVwxyZ123456789",
        data_dir=tmp_path,
        temp_dir=tmp_path / "tmp",
        db_path=tmp_path / "db.sqlite3",
        cache_dir=tmp_path / "cache",
    )
    qm = QueueManager(settings)
    mi = MediaInfo(url="https://youtu.be/abc", platform="YouTube", title="T")
    for i in range(MAX_STORED_SESSIONS + 50):
        qm.store_session(UserSession(session_id=f"s{i}", user_id=1, chat_id=1, media_info=mi, created_at=9e9))
    assert len(qm.sessions) <= MAX_STORED_SESSIONS

    assert await qm.try_acquire_ai(42) is True
    assert await qm.try_acquire_ai(42) is False
    await qm.release_ai(42)
    assert await qm.try_acquire_ai(42) is True
