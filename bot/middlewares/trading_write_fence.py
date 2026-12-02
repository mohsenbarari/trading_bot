"""Fail-closed Telegram Bot trading fence during emergency cutover."""
from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Router
from aiogram.types import CallbackQuery, Message, TelegramObject

from bot.telegram_callback_answer import answer_callback_query_via_runtime
from core.write_fence import TRADING_WRITE_FENCED_DETAIL, is_trading_write_fenced

logger = logging.getLogger(__name__)


class TradingWriteFenceMiddleware(BaseMiddleware):
    """Block trading mutations on Telegram Bot when ``TRADING_WRITE_FENCED`` is active."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if not is_trading_write_fenced():
            return await handler(event, data)

        logger.warning(
            "Blocked Telegram trading action due to active trading write fence",
            extra={
                "event": "trading_write_fence.telegram_blocked",
                "event_type": type(event).__name__,
            },
        )
        if isinstance(event, CallbackQuery) or (
            hasattr(event, "data") and callable(getattr(event, "answer", None))
        ):
            await answer_callback_query_via_runtime(
                event,  # type: ignore[arg-type]
                text=TRADING_WRITE_FENCED_DETAIL,
                show_alert=True,
                bot=data.get("bot"),
            )
            return None

        if isinstance(event, Message) or callable(getattr(event, "answer", None)):
            state = data.get("state")
            if state is not None and callable(getattr(state, "clear", None)):
                try:
                    await state.clear()
                except Exception:
                    logger.debug("Failed to clear FSM state under trading write fence", exc_info=True)
            await event.answer(TRADING_WRITE_FENCED_DETAIL)  # type: ignore[union-attr]
            return None

        return None


def install_trading_write_fence_middleware(router: Router) -> Router:
    """Idempotently attach ``TradingWriteFenceMiddleware`` to a trading router."""
    if getattr(router, "_trading_write_fence_installed", False):
        return router
    middleware = TradingWriteFenceMiddleware()
    router.message.middleware(middleware)
    router.callback_query.middleware(middleware)
    setattr(router, "_trading_write_fence_installed", True)
    return router
