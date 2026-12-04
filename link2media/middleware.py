"""Centralized security middleware: allowlist, blocklist, and anti-abuse rate limiting."""

from __future__ import annotations

import logging
import time
from collections import deque
from typing import Any, Awaitable, Callable, Deque, Dict

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject, Update

from .config import Settings
from .db import get_user_language
from .i18n import t

logger = logging.getLogger(__name__)

MAX_TRACKED_USERS = 10_000
AUTO_BAN_VIOLATIONS = 3
AUTO_BAN_WINDOW_SECONDS = 300.0
AUTO_BAN_DURATION_SECONDS = 300.0
NOTICE_COOLDOWN_SECONDS = 15.0


class SlidingWindowRateLimiter:
    """In-memory per-user and global sliding-window rate limiter with auto-cooldown."""

    def __init__(
        self,
        max_requests: int = 12,
        window_seconds: float = 60.0,
        global_max_requests: int = 120,
        ai_max_requests: int = 6,
    ) -> None:
        self.max_requests = max(1, max_requests)
        self.window_seconds = max(1.0, float(window_seconds))
        self.global_max_requests = max(10, global_max_requests)
        self.ai_max_requests = max(1, ai_max_requests)

        self._user_hits: Dict[int, Deque[float]] = {}
        self._user_ai_hits: Dict[int, Deque[float]] = {}
        self._global_hits: Deque[float] = deque()
        self._violations: Dict[int, Deque[float]] = {}
        self._muted_until: Dict[int, float] = {}
        self._last_notice: Dict[int, float] = {}

    def _prune_user_maps(self) -> None:
        """Keep memory strictly bounded under Sybil/spam attacks."""
        if len(self._user_hits) > MAX_TRACKED_USERS:
            # Drop oldest quarter of entries
            drop_count = MAX_TRACKED_USERS // 4
            for uid in list(self._user_hits.keys())[:drop_count]:
                self._user_hits.pop(uid, None)
                self._user_ai_hits.pop(uid, None)
                self._violations.pop(uid, None)
                self._last_notice.pop(uid, None)

    def _record_violation(self, user_id: int, now: float) -> bool:
        """Record a rate-limit hit; returns True if user was auto-muted."""
        v_q = self._violations.setdefault(user_id, deque())
        cutoff = now - AUTO_BAN_WINDOW_SECONDS
        while v_q and v_q[0] < cutoff:
            v_q.popleft()
        v_q.append(now)
        if len(v_q) >= AUTO_BAN_VIOLATIONS:
            self._muted_until[user_id] = now + AUTO_BAN_DURATION_SECONDS
            v_q.clear()
            logger.warning(
                "[SECURITY] Auto-muted user %s for %ds due to repeated rate-limit abuse",
                user_id,
                int(AUTO_BAN_DURATION_SECONDS),
            )
            return True
        return False

    def is_muted(self, user_id: int, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        until = self._muted_until.get(user_id, 0.0)
        if until > now:
            return True
        if until:
            self._muted_until.pop(user_id, None)
        return False

    def should_send_notice(self, user_id: int, now: float | None = None) -> bool:
        """Throttle error replies to abusers so the bot itself doesn't hit Telegram flood limits."""
        now = time.monotonic() if now is None else now
        last = self._last_notice.get(user_id, 0.0)
        if now - last >= NOTICE_COOLDOWN_SECONDS:
            self._last_notice[user_id] = now
            return True
        return False

    def check_request(self, user_id: int, now: float | None = None) -> tuple[bool, str]:
        """Check whether a general message/callback from user_id is permitted."""
        now = time.monotonic() if now is None else now
        if self.is_muted(user_id, now):
            return False, "muted"

        self._prune_user_maps()
        cutoff = now - self.window_seconds

        # Global anti-flood guard
        while self._global_hits and self._global_hits[0] < cutoff:
            self._global_hits.popleft()
        if len(self._global_hits) >= self.global_max_requests:
            logger.warning("[SECURITY] Global rate limit exceeded (%d/%ds)", self.global_max_requests, int(self.window_seconds))
            return False, "global_rate_limit"

        # Per-user window guard
        hits = self._user_hits.setdefault(user_id, deque())
        while hits and hits[0] < cutoff:
            hits.popleft()
        if len(hits) >= self.max_requests:
            self._record_violation(user_id, now)
            logger.warning("[SECURITY] Rate limit exceeded by user %s (%d/%ds)", user_id, self.max_requests, int(self.window_seconds))
            return False, "user_rate_limit"

        hits.append(now)
        self._global_hits.append(now)
        return True, "ok"

    def check_ai_request(self, user_id: int, now: float | None = None) -> bool:
        """Check stricter per-user rate limit for expensive AI (Gemini) operations."""
        now = time.monotonic() if now is None else now
        if self.is_muted(user_id, now):
            return False

        cutoff = now - self.window_seconds
        hits = self._user_ai_hits.setdefault(user_id, deque())
        while hits and hits[0] < cutoff:
            hits.popleft()
        if len(hits) >= self.ai_max_requests:
            self._record_violation(user_id, now)
            logger.warning("[SECURITY] AI rate limit exceeded by user %s (%d/%ds)", user_id, self.ai_max_requests, int(self.window_seconds))
            return False

        hits.append(now)
        return True


class SecurityMiddleware(BaseMiddleware):
    """Outer update middleware enforcing blocklist, allowlist, and rate limiting."""

    def __init__(self, settings: Settings, rate_limiter: SlidingWindowRateLimiter) -> None:
        self.settings = settings
        self.rate_limiter = rate_limiter

    async def __call__(
        self,
        handler: Callable[[TelegramObject, Dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: Dict[str, Any],
    ) -> Any:
        # Expose rate_limiter to handlers (for AI rate limit checks)
        data["rate_limiter"] = self.rate_limiter

        user_id: int | None = None
        message: Message | None = None
        callback: CallbackQuery | None = None

        if isinstance(event, Update):
            if event.message:
                message = event.message
                user_id = message.from_user.id if message.from_user else None
            elif event.callback_query:
                callback = event.callback_query
                user_id = callback.from_user.id if callback.from_user else None
            else:
                # Ignore unsupported update types (edited_message, channel_post, etc.)
                return None
        elif isinstance(event, Message):
            message = event
            user_id = message.from_user.id if message.from_user else None
        elif isinstance(event, CallbackQuery):
            callback = event
            user_id = callback.from_user.id if callback.from_user else None

        if user_id is None:
            return None

        # 1. Explicit blocklist — silently drop without wasting outbound API quota
        if user_id in self.settings.blocked_user_ids:
            logger.warning("[SECURITY] Dropped update from blocked user %s", user_id)
            return None

        # 2. Explicit allowlist — enforce across ALL commands, messages, and callbacks
        if self.settings.allowed_user_ids and user_id not in self.settings.allowed_user_ids:
            logger.warning("[SECURITY] Unauthorized access attempt by user %s", user_id)
            if self.rate_limiter.should_send_notice(user_id):
                try:
                    if callback:
                        await callback.answer(t("km", "not_allowed"), show_alert=True)
                    elif message and message.chat.type == "private":
                        await message.reply(t("km", "not_allowed"))
                except Exception:
                    pass
            return None

        # 3. Rate limiting & auto-cooldown anti-spam defense
        allowed, reason = self.rate_limiter.check_request(user_id)
        if not allowed:
            if reason != "muted" and self.rate_limiter.should_send_notice(user_id):
                try:
                    lang = await get_user_language(self.settings.db_path, user_id)
                    if callback:
                        await callback.answer(t(lang, "rate_limited"), show_alert=True)
                    elif message:
                        await message.reply(t(lang, "rate_limited"))
                except Exception:
                    pass
            return None

        return await handler(event, data)
