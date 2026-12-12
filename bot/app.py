from __future__ import annotations

import asyncio
import logging

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters
from telegram.request import HTTPXRequest

from bot.handlers import admin as admin_h
from bot.handlers import attendance as att_h
from bot.handlers import registration as h
from bot.handlers import review as review_h
from config.settings import Settings
from database.connection import close_pool, init_pool
from services import attendance, notifier, photo_storage

log = logging.getLogger(__name__)


async def _on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Lỗi xử lý update", exc_info=context.error)


async def _retry_uploads(context: ContextTypes.DEFAULT_TYPE) -> None:
    n = await asyncio.to_thread(photo_storage.retry_pending)
    if n:
        log.info("Retry upload: thành công %d ảnh", n)


async def _expire_pending_name_requests(context: ContextTypes.DEFAULT_TYPE) -> None:
    cancelled = await asyncio.to_thread(attendance.cancel_expired_pending_checkins)
    if cancelled:
        log.info("Đã hủy %d lượt check-in hết thời gian nhập tên", len(cancelled))
    for result in cancelled:
        try:
            await context.bot.send_message(
                result.telegram_chat_id,
                notifier.cancelled_message(),
                reply_to_message_id=result.telegram_message_id,
                allow_sending_without_reply=True,
            )
        except TelegramError as exc:
            log.warning(
                "Không gửi được thông báo hủy check-in: chat_id=%s message_id=%s error_type=%s",
                result.telegram_chat_id,
                result.telegram_message_id,
                type(exc).__name__,
            )


def run_bot(settings: Settings) -> None:
    settings.require("bot_token")
    photo_storage.configure(settings)

    async def post_init(app: Application) -> None:
        await asyncio.to_thread(init_pool, settings)

    async def post_shutdown(app: Application) -> None:
        await asyncio.to_thread(close_pool)

    builder = (
        Application.builder()
        .token(settings.bot_token)
        .concurrent_updates(8)
        .request(
            HTTPXRequest(
                connection_pool_size=16,
                read_timeout=20,
                write_timeout=20,
                connect_timeout=10,
                pool_timeout=10,
                media_write_timeout=45,
                httpx_kwargs={"trust_env": False},
            )
        )
        .get_updates_request(
            HTTPXRequest(
                connection_pool_size=4,
                read_timeout=15,
                write_timeout=20,
                connect_timeout=10,
                pool_timeout=10,
                httpx_kwargs={"trust_env": False},
            )
        )
        .post_init(post_init)
        .post_shutdown(post_shutdown)
    )
    app = builder.build()
    app.bot_data["settings"] = settings

    app.add_handler(CommandHandler("start", h.cmd_start))
    app.add_handler(CommandHandler("cancel", h.cmd_cancel))
    app.add_handler(CommandHandler("pending", h.cmd_pending))
    app.add_handler(CommandHandler("holiday", admin_h.cmd_holiday))
    app.add_handler(CommandHandler("review", review_h.cmd_review))
    app.add_handler(CommandHandler("resolve", review_h.cmd_resolve))
    app.add_handler(CommandHandler("reverify", review_h.cmd_reverify))
    app.add_handler(CallbackQueryHandler(h.on_decision, pattern=r"^reg:(ap|rj):\d+$"))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, att_h.on_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, h.on_text))
    app.add_error_handler(_on_error)

    if app.job_queue is not None:
        app.job_queue.run_repeating(_retry_uploads, interval=300, first=60, name="retry_uploads")
        app.job_queue.run_repeating(
            _expire_pending_name_requests,
            interval=20,
            first=20,
            name="expire_pending_name_requests",
        )
    else:
        log.warning("Thiếu job-queue: cài 'python-telegram-bot[job-queue]' để bật retry upload tự động")

    log.info("Bot khởi động (polling)")
    app.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY], bootstrap_retries=-1)
