"""Tests for AI translation and summarization service and text handlers."""

import pytest
from unittest.mock import patch, AsyncMock
from link2media.ai_service import translate_to_khmer, summarize_in_khmer
from link2media.handlers.keyboards import make_text_action_keyboard


@pytest.mark.asyncio
async def test_translate_empty_text():
    res = await translate_to_khmer("", api_key="test_key", lang="km")
    assert "មិនមានអត្ថបទ" in res


@pytest.mark.asyncio
async def test_summarize_empty_text():
    res = await summarize_in_khmer("   ", api_key="test_key", lang="km")
    assert "មិនមានអត្ថបទ" in res


@pytest.mark.asyncio
async def test_missing_api_key_returns_hint():
    res = await translate_to_khmer("Hello world", api_key=None, lang="km")
    assert "GEMINI_API_KEY" in res


@pytest.mark.asyncio
async def test_successful_gemini_call():
    with patch("link2media.ai_service._call_gemini_generate", new_callable=AsyncMock) as mock_call:
        mock_call.return_value = "សួស្តីពិភពលោក"
        result = await translate_to_khmer("Hello world", api_key="dummy_key", lang="km")
        assert result == "សួស្តីពិភពលោក"
        assert mock_call.called


def test_text_action_keyboard():
    kb = make_text_action_keyboard("sess123", "km")
    buttons = [btn for row in kb.inline_keyboard for btn in row]
    callbacks = [btn.callback_data for btn in buttons]
    assert "txt:tr:sess123" in callbacks
    assert "txt:sm:sess123" in callbacks
    assert "txt:c:sess123" in callbacks


@pytest.mark.asyncio
async def test_translate_media_segmented():
    from link2media.ai_service import translate_media_segmented
    with patch("link2media.ai_service._call_gemini_generate", new_callable=AsyncMock) as mock_call:
        mock_call.return_value = "1️⃣ ចំណងជើង\n2️⃣ ការពិពណ៌នា\n3️⃣ សំឡេង"
        res = await translate_media_segmented("Title", "Desc", "Transcript", api_key="test_key", lang="km")
        assert "ចំណងជើង" in res
        assert mock_call.called


@pytest.mark.asyncio
async def test_summarize_media_speech():
    from link2media.ai_service import summarize_media_speech
    with patch("link2media.ai_service._call_gemini_generate", new_callable=AsyncMock) as mock_call:
        mock_call.return_value = "🔹 ចំណុចសំខាន់"
        res = await summarize_media_speech("Title", "Desc", "Transcript", api_key="test_key", lang="km")
        assert "ចំណុចសំខាន់" in res
        assert mock_call.called


def test_sanitize_pure_khmer():
    from link2media.ai_service import sanitize_pure_khmer, contains_foreign_scripts
    mixed_text = "សួស្តី สวัสดี ពិភពលោក 特斯拉 thế giới ສະບាយດີ"
    assert contains_foreign_scripts(mixed_text) is True
    cleaned = sanitize_pure_khmer(mixed_text)
    assert contains_foreign_scripts(cleaned) is False
    assert "សួស្តី" in cleaned
    assert "ពិភពលោក" in cleaned
    assert "สวัสดี" not in cleaned
    assert "特斯拉" not in cleaned
    assert "thế giới" not in cleaned
    assert "ສະບាយດີ" not in cleaned


def test_khmer_and_english_allowed_together():
    from link2media.ai_service import contains_foreign_scripts, sanitize_pure_khmer
    bilingual = "ប្រតិបត្តិការ Operation High Jump នៅ Antarctica ឆ្នាំ 1946 #Antarctica"
    assert contains_foreign_scripts(bilingual) is False
    assert sanitize_pure_khmer(bilingual) == bilingual
    assert sanitize_pure_khmer("ឆានែល Hoài Nhi - Thầm Kín") == "ឆានែល Hoai Nhi - Tham Kin"


def test_extract_candidate_text_joins_multipart_and_skips_thought():
    from link2media.ai_service import _extract_candidate_text
    candidate = {
        "content": {
            "parts": [
                {"text": "internal reasoning", "thought": True},
                {"text": "ផ្នែកទី១ "},
                {"text": "ផ្នែកទី២ ចប់ដោយជោគជ័យ។", "thoughtSignature": "sig"},
            ]
        }
    }
    assert _extract_candidate_text(candidate) == "ផ្នែកទី១ ផ្នែកទី២ ចប់ដោយជោគជ័យ។"


def test_split_text_chunks_preserves_full_story():
    from link2media.ai_service import _split_text_chunks
    sentences = [f"Sentence number {i} tells the next event in the story." for i in range(1, 140)]
    full_text = " ".join(sentences)
    chunks = _split_text_chunks(full_text, max_chars=800)
    assert len(chunks) > 4
    assert all(len(c) <= 800 for c in chunks)
    rebuilt = " ".join(chunks)
    assert "Sentence number 1 " in rebuilt
    assert "Sentence number 70 " in rebuilt
    assert "Sentence number 139 " in rebuilt


@pytest.mark.asyncio
async def test_translate_media_segmented_chunks_long_transcript():
    from link2media.ai_service import translate_media_segmented
    long_transcript = " ".join([f"Paragraph {i} keeps unfolding details." for i in range(250)])
    call_prompts: list[str] = []

    async def fake_generate(prompt: str, api_key: str, timeout_seconds: int = 90) -> str:
        call_prompts.append(prompt)
        if "Part " in prompt:
            return f"បកប្រែ_{len(call_prompts)}"
        return "1️⃣ <b>ចំណងជើង (Title)៖</b>\nចំណងជើងសាកល្បង"

    with patch("link2media.ai_service._call_gemini_generate", side_effect=fake_generate):
        res = await translate_media_segmented("Test Title", None, long_transcript, api_key="test_key", lang="km")

    assert len(call_prompts) >= 3
    assert "1️⃣" in res
    assert "2️⃣" in res and "(គ្មានសេចក្តីពិពណ៌នា)" in res
    assert "3️⃣" in res
    assert "បកប្រែ_2" in res and f"បកប្រែ_{len(call_prompts)}" in res


def test_split_telegram_html_preserves_balanced_tags():
    from link2media.security import split_telegram_html
    body = "\n\n".join([f"Paragraph {i}: សាច់រឿងបន្តបន្ទាប់យ៉ាងលម្អិត។" for i in range(60)])
    html_text = f"<b>{body}</b>"
    chunks = split_telegram_html(html_text, max_len=600)
    assert len(chunks) >= 3
    for chunk in chunks:
        assert len(chunk) <= 600
        assert chunk.count("<b>") == chunk.count("</b>")


def test_subtitle_cleaning_and_selection():
    from link2media.extract import (
        _clean_subtitle_content,
        _is_usable_transcript,
        _pick_subtitle_language,
    )
    srt_raw = (
        "1\n00:00:00,000 --> 00:00:02,000\nWhat if Antarctica is hiding secrets?\n\n"
        "2\n00:00:02,000 --> 00:00:05,000\nWhat if Antarctica is hiding secrets? Yes, in 1946.\n\n"
        "3\n00:00:05,000 --> 00:00:07,000\n1946\n"
    )
    cleaned = _clean_subtitle_content(srt_raw)
    assert cleaned.startswith("What if Antarctica")
    assert " 1 " not in f" {cleaned} " and " 2 " not in f" {cleaned} "
    assert cleaned.count("What if Antarctica") == 1
    assert "1946" in cleaned

    # Auto-translated 'km' must NOT override original spoken 'en-orig'
    picked = _pick_subtitle_language({}, {"af": [], "km": [], "en-orig": [], "en": []}, orig_lang="en")
    assert picked == "en-orig"

    # Manual 'en' beats auto_subs 'km'
    picked_manual = _pick_subtitle_language({"en": []}, {"km": [], "en": []}, orig_lang="en")
    assert picked_manual == "en"

    # Tiny partial caption should fail usability check so audio transcription runs
    assert _is_usable_transcript("1 Seindah bunga", duration_seconds=10) is False
    assert _is_usable_transcript("Short overlay line only", duration_seconds=45) is False
    assert _is_usable_transcript(
        "This is a complete spoken narration sentence with real meaning.", duration_seconds=45
    ) is True

