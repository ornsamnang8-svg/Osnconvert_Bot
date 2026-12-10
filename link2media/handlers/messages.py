"""Message handler for receiving and validating video URLs."""

from __future__ import annotations

import asyncio
import html
import logging
import time
from typing import Any, Optional
from urllib.parse import urlparse

from aiogram import Bot, Router
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import InlineKeyboardMarkup, Message

from ..config import Settings
from ..db import get_user_language
from ..extract import extract_media_info
from ..i18n import t
from ..models import TextSession, UserSession
from ..queue_manager import QueueManager
from ..security import (
    extract_urls,
    generate_secure_id,
    identify_platform,
    validate_url,
    validate_url_redirects,
)
from .commands import is_allowed_user
from .keyboards import make_action_keyboard, make_text_action_keyboard
from .ui_helpers import format_media_card

logger = logging.getLogger(__name__)
router = Router(name="messages")


async def _safe_reply(
    message: Message,
    text: str,
    *,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    parse_mode: Optional[str] = None,
) -> Optional[Message]:
    """Send a reply with retries on transient Telegram network errors."""
    for attempt in range(3):
        try:
            kwargs: dict[str, Any] = {}
            if reply_markup is not None:
                kwargs["reply_markup"] = reply_markup
            if parse_mode is not None:
                kwargs["parse_mode"] = parse_mode
            return await message.reply(text, **kwargs)
        except TelegramNetworkError as exc:
            logger.warning("Telegram network error on reply (attempt %d/3): %s", attempt + 1, exc)
            if attempt < 2:
                await asyncio.sleep(0.6 * (attempt + 1))
            else:
                return None
    return None


async def _safe_edit(
    bot: Bot,
    chat_id: int,
    message_id: int,
    text: str,
    *,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    parse_mode: Optional[str] = "HTML",
    disable_web_page_preview: bool = True,
) -> None:
    """Edit a Telegram message with retries on transient network errors."""
    for attempt in range(3):
        try:
            await bot.edit_message_text(
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                reply_markup=reply_markup,
                parse_mode=parse_mode,
                disable_web_page_preview=disable_web_page_preview,
            )
            return
        except TelegramNetworkError as exc:
            logger.warning("Telegram network error on edit (attempt %d/3): %s", attempt + 1, exc)
            if attempt < 2:
                await asyncio.sleep(0.6 * (attempt + 1))


def _collect_message_urls(message: Message, text: str) -> list[str]:
    """Collect unique HTTP(S) URLs from message text and Telegram hyperlink entities."""
    found = extract_urls(text)
    seen = set(found)
    entities = list(message.entities or []) + list(message.caption_entities or [])
    for ent in entities:
        ent_url = getattr(ent, "url", None)
        if ent_url:
            for candidate in extract_urls(ent_url):
                if candidate not in seen:
                    seen.add(candidate)
                    found.append(candidate)
    return found


@router.message()
async def handle_incoming_text(
    message: Message,
    bot: Bot,
    settings: Settings,
    queue_mgr: QueueManager,
) -> None:
    """Process incoming chat messages containing media URLs or text to translate/summarize."""
    if not is_allowed_user(message, settings):
        await _safe_reply(message, t("km", "not_allowed"))
        return

    text = (message.text or message.caption or "").strip()
    user_id = message.from_user.id if message.from_user else 0
    lang = await get_user_language(settings.db_path, user_id)
    is_group = message.chat.type in ("group", "supergroup")

    urls = _collect_message_urls(message, text)
    if not urls:
        # In a group chat, ignore regular chat messages unless replying to or mentioning the bot
        if is_group:
            bot_info = await bot.get_me()
            is_reply_to_bot = bool(
                message.reply_to_message
                and message.reply_to_message.from_user
                and message.reply_to_message.from_user.id == bot_info.id
            )
            bot_username = (bot_info.username or "").lower()
            is_mentioned = bool(bot_username and f"@{bot_username}" in text.lower())

            if not (is_reply_to_bot or is_mentioned):
                return

            if bot_username:
                import re
                text = re.sub(rf"@{bot_username}\b", "", text, flags=re.IGNORECASE).strip()

        if len(text) >= 2:
            session_id = generate_secure_id()
            session = TextSession(
                session_id=session_id,
                user_id=user_id,
                chat_id=message.chat.id,
                text=text[:12000],
                created_at=time.time(),
            )
            queue_mgr.store_text_session(session)
            escaped_snippet = html.escape(text[:200] + ("…" if len(text) > 200 else ""))
            reply_text = f"{t(lang, 'text_options_title')}\n\n<i>\"{escaped_snippet}\"</i>"
            kb = make_text_action_keyboard(session_id, lang)
            await _safe_reply(message, reply_text, reply_markup=kb, parse_mode="HTML")
            return

        if not is_group:
            await _safe_reply(message, t(lang, "send_link_hint"))
        return

    if len(urls) > 1:
        # If share text contains extra non-video URLs alongside one supported video URL, pick it automatically
        supported_urls = [
            u for u in urls if identify_platform(urlparse(u).hostname or "") is not None
        ]
        if len(supported_urls) == 1:
            urls = supported_urls
        else:
            logger.info("User %s sent %d links; rejecting with one_link_only", user_id, len(urls))
            await _safe_reply(message, t(lang, "one_link_only"), parse_mode="HTML")
            return

    target_url = urls[0]
    logger.info("Incoming link from user %s (chat %s): %s", user_id, message.chat.id, target_url)

    # 1. Validate URL syntax, approved platform, and SSRF DNS check off the event loop
    is_valid, platform, err_key = await asyncio.to_thread(validate_url, target_url)
    if not is_valid:
        logger.warning("Rejected URL %s for user %s: %s", target_url, user_id, err_key)
        error_msg = t(lang, err_key or "invalid_url")
        await _safe_reply(message, error_msg, parse_mode="HTML")
        return

    # 2. Inspect shortener/share HTTP redirect chains hop-by-hop to defeat redirect SSRF
    redir_ok, redir_platform, redir_err, safe_url = await validate_url_redirects(target_url)
    if not redir_ok:
        logger.warning("[SECURITY] Rejected redirect URL for user %s: %s", user_id, redir_err)
        await _safe_reply(message, t(lang, redir_err or "blocked_destination"), parse_mode="HTML")
        return
    target_url = safe_url
    platform = redir_platform or platform

    assert platform is not None

    # Check if user already has an active downloading job
    can_run, busy_err = await queue_mgr.can_enqueue(user_id)
    if not can_run:
        logger.warning(
            "Queue rejected user %s (%s) — active=%d, waiting=%d",
            user_id,
            busy_err,
            queue_mgr.active_count,
            queue_mgr.waiting_count,
        )
        await _safe_reply(message, t(lang, busy_err or "busy_user"))
        return

    # Send initial status message
    status_msg = await _safe_reply(message, t(lang, "status_checking"))
    if status_msg is None:
        logger.error("Could not send initial status message to chat %s after retries", message.chat.id)
        return

    # Extract metadata under global check_semaphore concurrency guard
    async with queue_mgr.check_semaphore:
        media_info, extract_err_key, extract_detail = await extract_media_info(
            url=target_url,
            platform=platform,
            settings=settings,
        )

    if not media_info or extract_err_key:
        logger.warning(
            "Extraction failed for %s (%s): key=%s detail=%s",
            target_url,
            platform,
            extract_err_key,
            extract_detail,
        )
        err_k = extract_err_key or "err_unsupported"
        if err_k == "err_too_long":
            fail_text = t(lang, err_k, max_minutes=settings.max_duration_seconds // 60)
        else:
            fail_text = t(lang, err_k)
        await _safe_edit(
            bot,
            chat_id=message.chat.id,
            message_id=status_msg.message_id,
            text=f"{t(lang, 'status_failed')}\n\n{fail_text}",
            parse_mode="HTML",
        )
        return

    # Create session with cryptographically secure ID
    session_id = generate_secure_id()
    session = UserSession(
        session_id=session_id,
        user_id=user_id,
        chat_id=message.chat.id,
        media_info=media_info,
        created_at=time.time(),
        status_message_id=status_msg.message_id,
    )
    queue_mgr.store_session(session)

    # Format card
    card_text = format_media_card(media_info, lang, settings)
    card_text += f"\n\n{t(lang, 'choose_action')}"

    keyboard = make_action_keyboard(session_id, lang, media_info)

    await _safe_edit(
        bot,
        chat_id=message.chat.id,
        message_id=status_msg.message_id,
        text=card_text,
        reply_markup=keyboard,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
