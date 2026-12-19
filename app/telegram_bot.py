"""Lightweight async Telegram bot for 24/7 remote notifications and control."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import httpx

from app.config import TelegramConfig

if TYPE_CHECKING:
    from app.storage import BotStorage

logger = logging.getLogger("KosellBot.Telegram")


class TelegramController:
    """Handles seller alerts and remote management commands via Telegram Bot API."""

    def __init__(
        self,
        config: TelegramConfig,
        *,
        on_status: Callable[[], Awaitable[str]],
        on_balance: Callable[[], Awaitable[str]],
        on_sync: Callable[[], Awaitable[str]],
        on_confirm_enable: Callable[[], Awaitable[str]],
        on_disable_all: Callable[[], Awaitable[str]],
        on_orders: Callable[[], Awaitable[str]],
        on_toggle_ai: Callable[[bool], Awaitable[str]],
        storage: BotStorage | None = None,
        on_admin_bound: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.config = config
        self._storage = storage
        self._on_admin_bound = on_admin_bound
        self._on_status = on_status
        self._on_balance = on_balance
        self._on_sync = on_sync
        self._on_confirm_enable = on_confirm_enable
        self._on_disable_all = on_disable_all
        self._on_orders = on_orders
        self._on_toggle_ai = on_toggle_ai
        self._offset = 0
        self._stop_event = asyncio.Event()
        self._client = httpx.AsyncClient(timeout=40.0)
        self._load_persisted_admins()

    def _load_persisted_admins(self) -> None:
        if self._storage is None:
            return
        saved = self._storage.get_kv("tg_admin_chat_ids", [])
        if isinstance(saved, list):
            merged = list(dict.fromkeys([*self.config.admin_chat_ids, *(int(x) for x in saved if str(x).lstrip("-").isdigit())]))
            self.config.admin_chat_ids = merged

    def _persist_admin(self, chat_id: int) -> None:
        if chat_id not in self.config.admin_chat_ids:
            self.config.admin_chat_ids.append(chat_id)
        if self._storage is not None:
            self._storage.set_kv("tg_admin_chat_ids", list(self.config.admin_chat_ids))

    @property
    def is_enabled(self) -> bool:
        tok = self.config.bot_token.strip()
        return bool(self.config.enabled and tok and ":" in tok)

    @property
    def _api_base(self) -> str:
        return f"https://api.telegram.org/bot{self.config.bot_token.strip()}"

    async def aclose(self) -> None:
        self._stop_event.set()
        await self._client.aclose()

    def stop(self) -> None:
        self._stop_event.set()

    async def _api(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        resp = await self._client.post(f"{self._api_base}/{method}", json=payload)
        resp.raise_for_status()
        data = resp.json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram API error in {method}: {data}")
        return data

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text[:4000],
            "disable_web_page_preview": True,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        await self._api("sendMessage", payload)

    async def notify_admins(self, text: str, action: str | None = None) -> None:
        """Broadcast an alert to all configured admin chat IDs."""
        if not self.is_enabled or not self.config.admin_chat_ids:
            return

        markup: dict[str, Any] | None = None
        if action == "confirm_enable_lots":
            markup = {
                "inline_keyboard": [
                    [
                        {
                            "text": "✅ Включить лоты обратно",
                            "callback_data": "confirm_enable_lots",
                        }
                    ]
                ]
            }

        for cid in self.config.admin_chat_ids:
            try:
                await self.send_message(cid, text, reply_markup=markup)
            except Exception as exc:
                logger.warning("Не удалось отправить Telegram-уведомление в %s: %s", cid, exc)

    def _is_admin(self, chat_id: int) -> bool:
        return chat_id in self.config.admin_chat_ids

    async def run_polling(self) -> None:
        """Run Telegram long-polling loop until stopped."""
        if not self.is_enabled:
            logger.info("Telegram-бот отключён в настройках.")
            return

        logger.info("Telegram-бот запущен (админов: %d).", len(self.config.admin_chat_ids))
        while not self._stop_event.is_set():
            try:
                data = await self._api(
                    "getUpdates",
                    {
                        "offset": self._offset,
                        "timeout": 25,
                        "allowed_updates": ["message", "callback_query"],
                    },
                )
                for upd in data.get("result", []):
                    self._offset = max(self._offset, int(upd["update_id"]) + 1)
                    await self._handle_update(upd)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Ошибка polling Telegram: %s", exc)
                await asyncio.sleep(5)

    async def _handle_update(self, upd: dict[str, Any]) -> None:
        if "callback_query" in upd:
            cb = upd["callback_query"]
            cb_id = cb["id"]
            msg = cb.get("message") or {}
            chat_id = int((msg.get("chat") or {}).get("id", 0))
            data = str(cb.get("data", ""))

            if not self._is_admin(chat_id):
                await self._api("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Нет доступа"})
                return

            await self._api("answerCallbackQuery", {"callback_query_id": cb_id, "text": "Выполняю..."})
            reply = await self._dispatch_action(data)
            if reply:
                await self.send_message(chat_id, reply)
            return

        msg = upd.get("message")
        if not msg:
            return
        chat_id = int((msg.get("chat") or {}).get("id", 0))
        text = str(msg.get("text") or "").strip()
        if not text:
            return

        if not self.config.admin_chat_ids:
            self._persist_admin(chat_id)
            logger.info("✅ Автоматически привязан владелец Telegram Chat ID: %s", chat_id)
            await self.send_message(chat_id, "привет fr3akk")
            if self._on_admin_bound is not None:
                try:
                    await self._on_admin_bound()
                except Exception:
                    pass
            if text.split()[0].lower().split("@")[0] not in ("/start", "/help"):
                return

        if not self._is_admin(chat_id):
            await self.send_message(chat_id, "⛔ Доступ запрещён.")
            return

        cmd = text.split()[0].lower().split("@")[0]
        if cmd in ("/start", "/help"):
            await self.send_message(
                chat_id,
                "🤖 KosellRentalBot — панель управления 24/7:\n\n"
                "/status — статус бота, лотов и прибыли\n"
                "/balance — проверить баланс KOSell\n"
                "/sync — синхронизировать лоты (1/3/6/12/24ч)\n"
                "/orders — последние выданные аренды\n"
                "/enable_lots — включить лоты после пополнения\n"
                "/disable_lots — экстренно выключить все лоты\n"
                "/ai_on — включить ИИ-автоответчик\n"
                "/ai_off — выключить ИИ-автоответчик",
                reply_markup={
                    "inline_keyboard": [
                        [
                            {"text": "📊 Статус", "callback_data": "status"},
                            {"text": "💰 Баланс", "callback_data": "balance"},
                        ],
                        [
                            {"text": "🔄 Синхр. лотов", "callback_data": "sync"},
                            {"text": "📦 Заказы", "callback_data": "orders"},
                        ],
                        [
                            {"text": "✅ Включить лоты", "callback_data": "confirm_enable_lots"},
                            {"text": "🛑 Выкл. все лоты", "callback_data": "disable_all"},
                        ],
                    ]
                },
            )
            return

        action_map = {
            "/status": "status",
            "/balance": "balance",
            "/sync": "sync",
            "/enable_lots": "confirm_enable_lots",
            "/disable_lots": "disable_all",
            "/orders": "orders",
            "/ai_on": "ai_on",
            "/ai_off": "ai_off",
        }
        action = action_map.get(cmd)
        if action:
            reply = await self._dispatch_action(action)
            if reply:
                await self.send_message(chat_id, reply)

    async def _dispatch_action(self, action: str) -> str:
        try:
            if action == "status":
                return await self._on_status()
            if action == "balance":
                return await self._on_balance()
            if action == "sync":
                return await self._on_sync()
            if action == "confirm_enable_lots":
                return await self._on_confirm_enable()
            if action == "disable_all":
                return await self._on_disable_all()
            if action == "orders":
                return await self._on_orders()
            if action == "ai_on":
                return await self._on_toggle_ai(True)
            if action == "ai_off":
                return await self._on_toggle_ai(False)
        except Exception as exc:
            logger.exception("Ошибка выполнения команды Telegram '%s': %s", action, exc)
            return f"❌ Ошибка выполнения команды: {exc}"
        return ""
