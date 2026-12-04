"""Main entrypoint for Link2Media Telegram bot."""

from __future__ import annotations

import asyncio
import logging
import os
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import ErrorEvent

from .config import ConfigError, Settings, load_settings
from .db import init_db
from .handlers import main_router
from .middleware import SecurityMiddleware, SlidingWindowRateLimiter
from .queue_manager import QueueManager
from .security import SecretRedactingFilter

logger = logging.getLogger("link2media")


def setup_logging(log_level: str, settings: Settings | None = None) -> None:
    """Configure secure logging with automatic secret redaction across all handlers."""
    if sys.stdout and hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if sys.stderr and hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    level = getattr(logging, log_level.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )

    secrets_to_mask: list[str] = []
    if settings is not None:
        for val in (
            settings.bot_token,
            settings.gemini_api_key,
            settings.ytdlp_proxy,
            os.getenv("YTDLP_COOKIES_B64", "").strip(),
        ):
            if val:
                secrets_to_mask.append(val)

    redact_filter = SecretRedactingFilter(secrets_to_mask)
    root_logger = logging.getLogger()
    root_logger.addFilter(redact_filter)
    for handler in root_logger.handlers:
        handler.addFilter(redact_filter)

    # Suppress verbose HTTP logs from aiogram/aiohttp
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)


async def main() -> None:
    try:
        settings = load_settings(require_token=True)
    except ConfigError as exc:
        print(f"\n[ERROR] {exc}\n", file=sys.stderr)
        sys.exit(1)

    setup_logging(settings.log_level, settings)
    logger.info("Starting Link2Media bot...")
    if settings.allowed_user_ids:
        logger.info("Security allowlist active (%d allowed user IDs)", len(settings.allowed_user_ids))
    if settings.blocked_user_ids:
        logger.info("Security blocklist active (%d blocked user IDs)", len(settings.blocked_user_ids))

    # Initialize SQLite database
    await init_db(settings.db_path)
    logger.info("Database initialized at %s", settings.db_path)

    # Initialize queue manager and clean up old temp files
    queue_mgr = QueueManager(settings)
    queue_mgr.cleanup_stale_directories()

    # Initialize rate limiter and centralized outer security middleware
    rate_limiter = SlidingWindowRateLimiter(
        max_requests=settings.rate_limit_max_requests,
        window_seconds=settings.rate_limit_window_seconds,
        ai_max_requests=settings.ai_rate_limit_max_requests,
    )

    # Create Bot and Dispatcher
    bot = Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()

    # Enforce allowlist, blocklist, and anti-abuse rate limiting on EVERY incoming update
    dp.update.outer_middleware(SecurityMiddleware(settings, rate_limiter))

    @dp.error()
    async def handle_global_error(event: ErrorEvent) -> bool:
        logger.error("Unhandled update error: %s", event.exception)
        return True

    # Pass dependencies via dispatcher workflow data
    dp["settings"] = settings
    dp["queue_mgr"] = queue_mgr
    dp["rate_limiter"] = rate_limiter

    # Include main handlers router
    dp.include_router(main_router)

    # Verify bot credentials and get info
    try:
        bot_user = await bot.get_me()
        logger.info("Bot authenticated as @%s (id: %s)", bot_user.username, bot_user.id)
    except Exception as exc:
        logger.error("Failed to connect to Telegram Bot API with BOT_TOKEN: %s", exc)
        print("\n[ERROR] Could not authenticate with Telegram. Check your BOT_TOKEN in .env.\n", file=sys.stderr)
        await bot.session.close()
        sys.exit(1)

    logger.info("Bot is ready. Starting polling...")
    try:
        # Delete pending webhook if any to prevent conflicts with polling
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot, allowed_updates=["message", "callback_query"])
    except asyncio.CancelledError:
        logger.info("Bot polling cancelled.")
    finally:
        logger.info("Shutting down bot...")
        queue_mgr.cleanup_stale_directories()
        await bot.session.close()
        logger.info("Bot shutdown complete.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        pass
