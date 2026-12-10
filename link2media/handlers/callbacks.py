"""Callback query handlers for buttons and job execution."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Optional

from aiogram import Bot, Router
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup

from ..ai_service import (
    summarize_in_khmer,
    summarize_media_speech,
    translate_media_segmented,
    translate_to_khmer,
)
from ..config import Settings
from ..db import get_user_language, set_user_language
from ..download import execute_download_job
from ..extract import extract_video_transcript
from ..i18n import SUPPORTED_LANGS, t
from ..middleware import SlidingWindowRateLimiter
from ..models import DownloadResult, JobProgress, UserSession
from ..queue_manager import ActiveJob, QueueManager
from ..security import generate_secure_id, split_telegram_html
from .keyboards import (
    make_action_keyboard,
    make_audio_bitrates_keyboard,
    make_video_qualities_keyboard,
)
from .ui_helpers import StatusUpdater, format_media_card

logger = logging.getLogger(__name__)
router = Router(name="callbacks")


async def _send_html_chunks(
    message: Optional[object],
    output_text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> None:
    """Send long AI HTML output cleanly across balanced Telegram message chunks."""
    if not message:
        return
    chunks = split_telegram_html(output_text, max_len=3900)
    if not chunks:
        return

    async def _edit_or_reply(idx: int, chunk: str, kb: Optional[InlineKeyboardMarkup]) -> None:
        is_first = idx == 0
        try:
            if is_first:
                await message.edit_text(chunk, reply_markup=kb, parse_mode="HTML")  # type: ignore[attr-defined]
            else:
                await message.reply(chunk, reply_markup=kb, parse_mode="HTML")  # type: ignore[attr-defined]
        except TelegramBadRequest:
            # Safe plain-text fallback if any entity edge case still causes TelegramBadRequest
            plain = re.sub(r"</?(?:b|i|code)>", "", chunk)
            if is_first:
                await message.edit_text(plain, reply_markup=kb)  # type: ignore[attr-defined]
            else:
                await message.reply(plain, reply_markup=kb)  # type: ignore[attr-defined]

    last_idx = len(chunks) - 1
    for i, chunk in enumerate(chunks):
        kb = reply_markup if i == last_idx else None
        await _edit_or_reply(i, chunk, kb)


async def run_job_pipeline(
    bot: Bot,
    settings: Settings,
    queue_mgr: QueueManager,
    job: ActiveJob,
    session: UserSession,
    target_type: str,
    target_option: object,
    lang: str,
) -> None:
    """Background task executing the queued download and upload pipeline."""
    updater = StatusUpdater(
        bot=bot,
        chat_id=job.chat_id,
        message_id=session.status_message_id or 0,
        min_interval=settings.status_interval,
    )

    # Status: Queued
    pos = queue_mgr.get_queue_position(job.job_id)
    if pos > 1:
        await updater.update(t(lang, "status_queued_pos", position=pos), force=True)
    else:
        await updater.update(t(lang, "status_queued"), force=True)

    try:
        # Wait for concurrency slot
        async with queue_mgr.semaphore:
            if job.cancel_event.is_set():
                await updater.update(t(lang, "cancelled"), force=True)
                return

            await updater.update(t(lang, "status_downloading"), force=True)

            # Monitor progress queue asynchronously
            async def _monitor_progress() -> None:
                while not job.cancel_event.is_set():
                    try:
                        progress = await asyncio.wait_for(job.progress_queue.get(), timeout=1.0)
                        if progress.stage == "downloading":
                            if progress.percent is not None:
                                text = t(lang, "status_downloading_pct", percent=int(progress.percent))
                            else:
                                text = t(lang, "status_downloading")
                            await updater.update(text)
                        elif progress.stage == "converting":
                            await updater.update(t(lang, "status_converting"))
                        job.progress_queue.task_done()
                    except asyncio.TimeoutError:
                        continue
                    except asyncio.CancelledError:
                        break

            progress_task = asyncio.create_task(_monitor_progress())

            try:
                res: DownloadResult = await execute_download_job(
                    url=session.media_info.url,
                    target_type=target_type,
                    target_option=target_option,
                    title=session.media_info.title,
                    uploader=session.media_info.uploader,
                    settings=settings,
                    job_id=job.job_id,
                    progress_queue=job.progress_queue,
                    cancel_event=job.cancel_event,
                )
            finally:
                progress_task.cancel()
                try:
                    await progress_task
                except asyncio.CancelledError:
                    pass

            if job.cancel_event.is_set() or not res.success:
                err_k = res.error_key or "err_internal"
                if res.error_key == "err_too_large" and res.file_size_bytes:
                    mb = res.file_size_bytes / 1_000_000
                    max_mb = settings.max_upload_bytes / 1_000_000
                    err_text = t(lang, "err_too_large", size_mb=f"{mb:.1f}", max_mb=int(max_mb))
                elif res.error_key == "err_too_long":
                    err_text = t(lang, "err_too_long", max_minutes=settings.max_duration_seconds // 60)
                else:
                    err_text = t(lang, err_k)

                logger.warning(
                    "Job %s ended without upload (chat=%s, key=%s, detail=%s)",
                    job.job_id,
                    job.chat_id,
                    err_k,
                    res.error_detail,
                )
                await updater.update(f"{t(lang, 'status_failed')}\n\n{err_text}", force=True)
                return

            # Stage: Uploading to Telegram
            await updater.update(t(lang, "status_uploading"), force=True)

            bot_info = await bot.get_me()
            bot_username = bot_info.username or "Link2MediaBot"
            caption = t(lang, "file_caption", bot_username=bot_username)

            if target_type == "video" and not session.media_info.has_audio:
                caption = f"{t(lang, 'video_no_audio_note')}\n\n{caption}"

            assert res.file_path is not None
            logger.info("Uploading %s (%s bytes) to chat %s...", target_type, res.file_size_bytes, job.chat_id)
            try:
                if target_type == "video":
                    v_file = FSInputFile(str(res.file_path))
                    th_file = FSInputFile(str(res.thumbnail_path)) if res.thumbnail_path else None
                    await bot.send_video(
                        chat_id=job.chat_id,
                        video=v_file,
                        duration=res.duration_seconds,
                        width=res.width,
                        height=res.height,
                        thumbnail=th_file,
                        caption=caption,
                        supports_streaming=True,
                        request_timeout=300,
                    )
                else:
                    a_file = FSInputFile(str(res.file_path))
                    await bot.send_audio(
                        chat_id=job.chat_id,
                        audio=a_file,
                        duration=res.duration_seconds,
                        title=res.title,
                        performer=session.media_info.uploader,
                        caption=caption,
                        request_timeout=300,
                    )
            except (TelegramNetworkError, TelegramBadRequest) as exc:
                logger.error("Telegram upload failed for job %s (chat %s): %s", job.job_id, job.chat_id, exc)
                await updater.update(f"{t(lang, 'status_failed')}\n\n{t(lang, 'err_upload')}", force=True)
                return

            logger.info("Successfully uploaded %s to chat %s", target_type, job.chat_id)

            # Stage: Done
            await updater.update(t(lang, "status_done"), force=True)

    except asyncio.CancelledError:
        await updater.update(t(lang, "cancelled"), force=True)
    except Exception as exc:
        logger.exception("Error during job execution: %s", exc)
        await updater.update(f"{t(lang, 'status_failed')}\n\n{t(lang, 'err_internal')}", force=True)
    finally:
        await queue_mgr.unregister_job(job.job_id)
        queue_mgr.remove_session(session.session_id)


@router.callback_query()
async def handle_callback_query(
    query: CallbackQuery,
    bot: Bot,
    settings: Settings,
    queue_mgr: QueueManager,
    rate_limiter: Optional[SlidingWindowRateLimiter] = None,
) -> None:
    data = query.data or ""
    if not query.from_user:
        return
    user_id = query.from_user.id

    # Defense-in-depth authorization check on callbacks (even if called outside middleware)
    if user_id in settings.blocked_user_ids:
        return
    if settings.allowed_user_ids and user_id not in settings.allowed_user_ids:
        logger.warning("[SECURITY] Unauthorized callback attempt by user %s", user_id)
        await query.answer(t("km", "not_allowed"), show_alert=True)
        return

    lang = await get_user_language(settings.db_path, user_id)
    chat_id = query.message.chat.id if query.message else None

    # 1. Language change
    if data.startswith("lang:"):
        new_lang = data.split(":", 1)[1]
        if new_lang not in SUPPORTED_LANGS:
            await query.answer(t(lang, "expired_button"), show_alert=True)
            return
        await set_user_language(settings.db_path, user_id, new_lang)
        await query.answer()
        if query.message:
            await query.message.edit_text(t(new_lang, "language_set"))
        return

    # Check for session-based callbacks: act:*, vq:*, aq:*, ai:*, txt:*
    parts = data.split(":")
    if len(parts) != 3:
        await query.answer(t(lang, "expired_button"), show_alert=True)
        return

    prefix, action_val, session_id = parts[0], parts[1], parts[2]

    # Handle text session callbacks: txt:*
    if prefix == "txt":
        txt_session = queue_mgr.get_text_session(session_id)
        if not txt_session:
            await query.answer(t(lang, "expired_button"), show_alert=True)
            return
        if txt_session.user_id != user_id or (chat_id is not None and txt_session.chat_id != chat_id):
            await query.answer(t(lang, "not_your_button"), show_alert=True)
            return

        if action_val == "c":
            await query.answer()
            queue_mgr.remove_text_session(session_id)
            if query.message:
                await query.message.edit_text(t(lang, "cancelled"))
            return

        if action_val not in ("tr", "sm"):
            await query.answer(t(lang, "expired_button"), show_alert=True)
            return

        if rate_limiter and not rate_limiter.check_ai_request(user_id):
            await query.answer(t(lang, "rate_limited"), show_alert=True)
            return

        if not await queue_mgr.try_acquire_ai(user_id):
            await query.answer(t(lang, "ai_busy"), show_alert=True)
            return

        await query.answer()
        try:
            async with queue_mgr.ai_semaphore:
                if action_val == "tr":
                    if query.message:
                        await query.message.edit_text(t(lang, "status_translating"))
                    result = await translate_to_khmer(txt_session.text, settings.gemini_api_key, lang)
                    header = t(lang, "translate_result_title")
                else:
                    if query.message:
                        await query.message.edit_text(t(lang, "status_summarizing"))
                    result = await summarize_in_khmer(txt_session.text, settings.gemini_api_key, lang)
                    header = t(lang, "summarize_result_title")

            output_text = f"{header}\n\n{result}"
            await _send_html_chunks(query.message, output_text, reply_markup=None)
        finally:
            await queue_mgr.release_ai(user_id)
        return

    session = queue_mgr.get_session(session_id)
    if not session:
        await query.answer(t(lang, "expired_button"), show_alert=True)
        return

    # Strict user + chat ownership check (prevents cross-chat replay)
    if session.user_id != user_id or (chat_id is not None and session.chat_id != chat_id):
        await query.answer(t(lang, "not_your_button"), show_alert=True)
        return

    # AI translation / summarization for media session
    if prefix == "ai":
        if action_val not in ("tr", "sm"):
            await query.answer(t(lang, "expired_button"), show_alert=True)
            return

        if rate_limiter and not rate_limiter.check_ai_request(user_id):
            await query.answer(t(lang, "rate_limited"), show_alert=True)
            return

        if not await queue_mgr.try_acquire_ai(user_id):
            await query.answer(t(lang, "ai_busy"), show_alert=True)
            return

        await query.answer()

        back_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text=t(lang, "btn_back"), callback_data=f"act:b:{session_id}"),
                    InlineKeyboardButton(text=t(lang, "btn_cancel"), callback_data=f"act:c:{session_id}"),
                ]
            ]
        )

        try:
            async with queue_mgr.ai_semaphore:
                # Extract transcript / subtitles if not already extracted
                if session.media_info.transcript is None:
                    if query.message:
                        await query.message.edit_text(t(lang, "status_extracting_transcript"))
                    session.media_info.transcript = await extract_video_transcript(
                        session.media_info.url,
                        api_key=settings.gemini_api_key,
                        settings=settings,
                        duration_seconds=session.media_info.duration_seconds,
                    )

                if action_val == "tr":
                    if query.message:
                        await query.message.edit_text(t(lang, "status_translating"))
                    result = await translate_media_segmented(
                        title=session.media_info.title,
                        description=session.media_info.description,
                        transcript=session.media_info.transcript,
                        api_key=settings.gemini_api_key,
                        lang=lang,
                    )
                    output_text = f"🌐 <b>ការបកប្រែជាភាសាខ្មែរ៖</b>\n\n{result}"
                else:
                    if query.message:
                        await query.message.edit_text(t(lang, "status_summarizing"))
                    output_text = await summarize_media_speech(
                        title=session.media_info.title,
                        description=session.media_info.description,
                        transcript=session.media_info.transcript,
                        api_key=settings.gemini_api_key,
                        lang=lang,
                    )
        finally:
            await queue_mgr.release_ai(user_id)

        await _send_html_chunks(query.message, output_text, reply_markup=back_kb)
        return

    # 2. Main menu choices
    if prefix == "act":
        if action_val == "c":
            # Cancel
            await query.answer()
            queue_mgr.remove_session(session_id)
            await queue_mgr.cancel_user_job(user_id)
            if query.message:
                await query.message.edit_text(t(lang, "cancelled"))
            return

        elif action_val == "b":
            # Back to main menu
            await query.answer()
            card_text = format_media_card(session.media_info, lang, settings)
            card_text += f"\n\n{t(lang, 'choose_action')}"
            kb = make_action_keyboard(session_id, lang, session.media_info)
            if query.message:
                await query.message.edit_text(card_text, reply_markup=kb, parse_mode="HTML")
            return

        elif action_val == "v":
            # Show video qualities
            await query.answer()
            card_text = format_media_card(session.media_info, lang, settings)
            card_text += f"\n\n{t(lang, 'choose_quality')}"

            max_mb = int(settings.max_upload_bytes / 1_000_000)
            has_oversized = any(o.is_oversized for o in session.media_info.video_qualities)
            if has_oversized:
                card_text += f"\n\n{t(lang, 'some_too_large', max_mb=max_mb)}"

            all_oversized = all(o.is_oversized for o in session.media_info.video_qualities)
            if all_oversized:
                card_text += f"\n\n{t(lang, 'no_video_fits', max_mb=max_mb)}"

            kb = make_video_qualities_keyboard(session_id, lang, session.media_info.video_qualities)
            if query.message:
                await query.message.edit_text(card_text, reply_markup=kb, parse_mode="HTML")
            return

        elif action_val == "a":
            # Show audio bitrates
            await query.answer()
            card_text = format_media_card(session.media_info, lang, settings)
            card_text += f"\n\n{t(lang, 'choose_bitrate')}"

            if session.media_info.source_audio_bitrate_kbps:
                card_text += f"\n\n{t(lang, 'source_audio', kbps=session.media_info.source_audio_bitrate_kbps)}"

            kb = make_audio_bitrates_keyboard(session_id, lang, session.media_info)
            if query.message:
                await query.message.edit_text(card_text, reply_markup=kb, parse_mode="HTML")
            return

    # 3. Start download job (Video Quality or Audio Quality)
    if prefix not in ("vq", "aq"):
        await query.answer(t(lang, "expired_button"), show_alert=True)
        return

    target_type = "video" if prefix == "vq" else "audio"
    target_option = None

    if prefix == "vq":
        if not action_val.isdigit():
            await query.answer(t(lang, "expired_button"), show_alert=True)
            return
        target_height = int(action_val)
        target_option = next(
            (o for o in session.media_info.video_qualities if o.height == target_height),
            None,
        )
        if not target_option:
            await query.answer(t(lang, "expired_button"), show_alert=True)
            return

    elif prefix == "aq":
        if not action_val.isdigit():
            await query.answer(t(lang, "expired_button"), show_alert=True)
            return
        target_bitrate = int(action_val)
        target_option = next(
            (o for o in session.media_info.audio_options if o.bitrate_kbps == target_bitrate),
            None,
        )
        if not target_option:
            await query.answer(t(lang, "expired_button"), show_alert=True)
            return

    # Check enqueue permission
    can_run, enqueue_err = await queue_mgr.can_enqueue(user_id)
    if not can_run:
        await query.answer(t(lang, enqueue_err or "busy_user"), show_alert=True)
        return

    await query.answer()

    # Create job with cryptographically secure ID
    job_id = generate_secure_id()
    job_dir = settings.temp_dir / f"job_{job_id}"
    job = ActiveJob(
        job_id=job_id,
        user_id=user_id,
        chat_id=query.message.chat.id if query.message else user_id,
        temp_dir=job_dir,
    )
    registered = await queue_mgr.register_job(job)
    if not registered:
        await query.answer(t(lang, "busy_user"), show_alert=True)
        return

    # Remove inline keyboard
    if query.message:
        try:
            await query.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass

    # Launch background job
    job_task = asyncio.create_task(
        run_job_pipeline(
            bot=bot,
            settings=settings,
            queue_mgr=queue_mgr,
            job=job,
            session=session,
            target_type=target_type,
            target_option=target_option,
            lang=lang,
        )
    )
    job.task = job_task
