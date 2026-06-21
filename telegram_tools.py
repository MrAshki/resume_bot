import asyncio
import logging
import os
import re
from typing import Callable

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import Application, CallbackQueryHandler, ContextTypes, MessageHandler, filters

from llm import call_llm
from memory import find_candidate_by_name, get_all_candidates, get_candidates_today

load_dotenv()

logger = logging.getLogger(__name__)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")

_approval_callbacks: dict[str, Callable[[bool], None]] = {}
_app: Application | None = None
_bot_loop: asyncio.AbstractEventLoop | None = None


def _chat_ok(update: Update) -> bool:
    chat_id = str(update.effective_chat.id) if update.effective_chat else ""
    return chat_id == str(TELEGRAM_CHAT_ID)


async def send_message(text: str, reply_markup: InlineKeyboardMarkup | None = None) -> None:
    if _app is None:
        logger.warning("Telegram bot not started; message not sent: %s", text[:80])
        return
    await _app.bot.send_message(
        chat_id=TELEGRAM_CHAT_ID,
        text=text,
        reply_markup=reply_markup,
    )


def _run_on_bot_loop(coro) -> None:
    if _bot_loop is None:
        asyncio.run(coro)
        return
    future = asyncio.run_coroutine_threadsafe(coro, _bot_loop)
    future.result(timeout=30)


async def post_summary(summary: str, name: str) -> None:
    await send_message(f"Summary for {name}:\n\n{summary}")


async def post_approval_request(thread_id: str, name: str, slot_display: str) -> None:
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Yes", callback_data=f"approve:{thread_id}:yes"),
                InlineKeyboardButton("No", callback_data=f"approve:{thread_id}:no"),
            ]
        ]
    )
    await send_message(
        f"Schedule {name} for {slot_display}?\nReply yes/no or use the buttons below.",
        reply_markup=keyboard,
    )


def register_approval_callback(thread_id: str, callback: Callable[[bool], None]) -> None:
    _approval_callbacks[thread_id] = callback


async def _handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _chat_ok(update) or not update.callback_query:
        return
    query = update.callback_query
    await query.answer()
    data = query.data or ""
    if not data.startswith("approve:"):
        return
    parts = data.split(":")
    if len(parts) != 3:
        return
    _, thread_id, decision = parts
    approved = decision == "yes"
    cb = _approval_callbacks.pop(thread_id, None)
    if cb:
        cb(approved)
    await send_message(f"Approval recorded: {'yes' if approved else 'no'}")


async def _handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _chat_ok(update) or not update.message or not update.message.text:
        return
    text = update.message.text.strip()

    approve_match = re.match(r"^(yes|no)$", text, re.IGNORECASE)
    if approve_match and _approval_callbacks:
        thread_id = next(iter(_approval_callbacks))
        approved = text.lower() == "yes"
        cb = _approval_callbacks.pop(thread_id, None)
        if cb:
            cb(approved)
        await send_message(f"Approval recorded: {text.lower()}")
        return

    await _handle_chatbot_query(text)


async def _handle_chatbot_query(text: str) -> None:
    """Answer free-text questions using memory + sheet context."""
    from google_tools import get_sheet_rows

    today = get_candidates_today()
    recent = get_all_candidates(limit=20)
    sheet_rows = get_sheet_rows()

    context_data = {
        "question": text,
        "candidates_today": today,
        "recent_candidates": recent,
        "sheet_rows": sheet_rows[-20:] if sheet_rows else [],
    }

    reschedule_match = re.search(r"reschedule\s+(.+)", text, re.IGNORECASE)
    if reschedule_match:
        name = reschedule_match.group(1).strip()
        candidate = find_candidate_by_name(name)
        if candidate:
            context_data["reschedule_target"] = candidate
        else:
            await send_message(f"No candidate found matching '{name}'.")
            return

    answer = call_llm(
        "summary",
        f"You are a hiring assistant chatbot. Answer the user's question using the data below. "
        f"Be concise and factual.\n\nData:\n{context_data}\n\nQuestion: {text}",
    )
    await send_message(str(answer))


def post_summary_sync(summary: str, name: str) -> None:
    _run_on_bot_loop(post_summary(summary, name))


def post_approval_request_sync(thread_id: str, name: str, slot_display: str) -> None:
    _run_on_bot_loop(post_approval_request(thread_id, name, slot_display))


def start_bot(on_ready: Callable[[], None] | None = None) -> Application:
    global _app, _bot_loop
    _app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()
    _app.add_handler(CallbackQueryHandler(_handle_callback))
    _app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, _handle_text))

    async def _post_init(app: Application) -> None:
        global _bot_loop
        _bot_loop = asyncio.get_running_loop()
        if on_ready:
            on_ready()

    _app.post_init = _post_init
    return _app


def run_bot_polling() -> None:
    app = start_bot()
    logger.info("Starting Telegram bot polling")
    app.run_polling(drop_pending_updates=True)
