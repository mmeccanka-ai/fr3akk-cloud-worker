"""Auto-responder for FunPay buyer chats: Gemini / Groq AI + built-in smart FR3AKK fallback."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Awaitable, Callable

import httpx

from app.config import AIResponderConfig
from app.storage import BotStorage

logger = logging.getLogger("KosellBot.AI")

CALL_SELLER_TAG = "[CALL_SELLER]"

_ISSUE_RE = re.compile(
    r"(?:неверн|не\s+подход|не\s+работа|ошибк|бан|забан|возврат|верни|обман|скам|кинул|"
    r"не\s+запуска|вылета|выкинул|кто-то\s+игра|занят|жалоб|арбитраж|мошен|невалид)",
    re.IGNORECASE,
)
_GREETING_RE = re.compile(
    r"(?:^|\b)(?:привет|прив|ку|хай|здаров|здравствуй|добрый|доброе|тут|на\s+месте|"
    r"живой|онлайн|работаешь|ау|алло|hello|hi)(?:\b|$|[!?.])",
    re.IGNORECASE,
)
_THANKS_RE = re.compile(
    r"(?:спасибо|спс|благодар|отлично|супер|круто|класс|топ|подтвердил|подтверждаю|оставил\s+отзыв)",
    re.IGNORECASE,
)
_GUARD_HELP_RE = re.compile(
    r"(?:гвард|guard|почт|подтверд|войти|зайти|инструкц|пароль|логин|код)",
    re.IGNORECASE,
)
_EXTEND_HELP_RE = re.compile(r"(?:продл|ещ[её]\s+час|доплат|добав.*час)", re.IGNORECASE)
_BUY_INFO_RE = re.compile(
    r"(?:есть|наличи|купить|оплат|сразу|выда|сколько|цен|час|срок|автовыдач|как\s+работа|можно|аккаунт|игр)",
    re.IGNORECASE,
)


class AIResponder:
    """Generates short, helpful Russian replies in FunPay buyer chats (AI + smart built-in rules)."""

    def __init__(
        self,
        config: AIResponderConfig,
        storage: BotStorage,
        *,
        catalog_context_provider: Callable[[], str] | None = None,
        on_call_seller: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.config = config
        self.storage = storage
        self._catalog_context_provider = catalog_context_provider
        self._on_call_seller = on_call_seller
        self._last_reply_at: dict[str, float] = {}
        self._last_generic_at: dict[str, float] = {}
        self._client = httpx.AsyncClient(timeout=25.0)

    async def aclose(self) -> None:
        await self._client.aclose()

    @property
    def has_llm_key(self) -> bool:
        return bool(self.config.api_key.strip())

    @property
    def is_ready(self) -> bool:
        return bool(self.config.enabled and (self.has_llm_key or self.config.smart_fallback_enabled))

    def set_enabled(self, enabled: bool) -> None:
        self.config.enabled = enabled

    async def generate_reply(
        self,
        *,
        chat_id: str,
        buyer_username: str,
        user_message: str,
    ) -> str | None:
        """Return an AI or smart-rule response, or None if disabled / on cooldown."""
        if not self.is_ready:
            return None

        text = (user_message or "").strip()
        if not text:
            return None

        now = time.monotonic()
        last = self._last_reply_at.get(chat_id, 0.0)
        if now - last < self.config.cooldown_seconds:
            logger.debug("Cooldown автоответчика активен для чата %s", chat_id)
            return None

        has_active_rental = self.storage.get_latest_order_for_chat(
            chat_id, buyer_username=buyer_username
        ) is not None

        if self.config.reply_only_without_active_rental and has_active_rental:
            return None

        reply = ""
        escalate = False

        # 1. Try external LLM API (Gemini / Groq / OpenAI-compatible) if API key is configured.
        if self.has_llm_key:
            history = self.storage.get_chat_history(
                chat_id, limit=self.config.max_history_messages
            )
            system_prompt = self._build_system_prompt()
            try:
                if self.config.provider == "gemini":
                    raw_reply = await self._call_gemini(system_prompt, history, text)
                else:
                    raw_reply = await self._call_openai_compatible(system_prompt, history, text)
                reply = (raw_reply or "").strip()
                if CALL_SELLER_TAG in reply:
                    escalate = True
                    reply = reply.replace(CALL_SELLER_TAG, "").strip()
            except Exception as exc:
                logger.error("Ошибка ИИ-автоответа (%s): %s", self.config.provider, exc)

        # 2. Built-in smart FR3AKK rule responder when no API key is configured (or LLM failed).
        if not reply and self.config.smart_fallback_enabled:
            rule_reply, rule_escalate = self._smart_rule_reply(
                text, chat_id=chat_id, has_active_rental=has_active_rental
            )
            if rule_reply:
                reply = rule_reply
                escalate = escalate or rule_escalate

        if not reply:
            return None

        self._last_reply_at[chat_id] = time.monotonic()
        self.storage.append_chat_message(chat_id, "user", text)
        self.storage.append_chat_message(chat_id, "assistant", reply)

        if escalate and self._on_call_seller is not None:
            alert = (
                f"🙋 Автоответчик позвал продавца в чат FunPay!\n"
                f"Покупатель: {buyer_username or chat_id}\n"
                f"Сообщение: {text}\n"
                f"Ответ бота: {reply}"
            )
            try:
                await self._on_call_seller(alert)
            except Exception as exc:
                logger.warning("Не удалось отправить эскалацию: %s", exc)

        return reply

    def _smart_rule_reply(
        self, text: str, *, chat_id: str, has_active_rental: bool
    ) -> tuple[str | None, bool]:
        """Instant zero-key Russian auto-replies tailored for FR3AKK rental store."""
        if _ISSUE_RE.search(text):
            return (
                "Понял вас! Передал ваше сообщение продавцу FR3AKK — скоро подключится в этот чат и поможет решить вопрос 🙏",
                True,
            )

        if _THANKS_RE.search(text):
            return (
                "Спасибо за покупку в магазине FR3AKK! 🔥 Будем очень рады хорошему отзыву — обращайтесь ещё!",
                False,
            )

        if _EXTEND_HELP_RE.search(text):
            return (
                "⏱ Чтобы продлить активную аренду, напишите в чат «продлить» (или «+», когда бот напомнит за 15 минут до конца) — я сразу создам лот продления по 1 часу на нужное вам количество часов!",
                False,
            )

        if _GUARD_HELP_RE.search(text):
            if has_active_rental:
                return (
                    "🔐 Чтобы получить код Steam Guard, просто напишите в этот чат: !код\n"
                    "🔑 Чтобы повторно получить логин и пароль — напишите: !данные",
                    False,
                )
            return (
                "🔑 Сразу после оплаты бот автоматически пришлёт логин и пароль от Steam в этот чат. "
                "Когда Steam попросит код Steam Guard — просто напишите в чат !код, и бот сразу выдаст код!",
                False,
            )

        if _GREETING_RE.search(text):
            return (
                "Привет! 👋 Да, на месте — магазин FR3AKK работает автоматически 24/7! "
                "Оплачивайте нужный лот: логин и пароль придут сразу в этот чат, а код Steam Guard — по команде !код ⚡",
                False,
            )

        if _BUY_INFO_RE.search(text):
            return (
                "✅ Все активные лоты в наличии — автовыдача работает 24/7! "
                "После оплаты бот сразу выдаст аккаунт Steam в этот чат, код Steam Guard приходит по команде !код, "
                "а за 15 минут до конца аренды можно продлить время прямо в чате.",
                False,
            )

        # Generic fallback: answer once every 3 minutes per chat so we never spam
        now = time.monotonic()
        if now - self._last_generic_at.get(chat_id, 0.0) < 180.0:
            return None, False
        self._last_generic_at[chat_id] = now
        return (
            "👋 Здравствуйте! Вам отвечает авто-помощник магазина FR3AKK. "
            "Заказы выдаются автоматически 24/7 сразу после оплаты, код Steam Guard — по команде !код, продление — по команде «продлить». "
            "Если у вас особый вопрос — продавец увидит чат и ответит вам лично!",
            False,
        )

    def _build_system_prompt(self) -> str:
        base = self.config.system_prompt.strip()
        extra = ""
        if self._catalog_context_provider is not None:
            try:
                extra = self._catalog_context_provider().strip()
            except Exception:
                extra = ""
        if extra:
            return f"{base}\n\nАктуальный каталог и цены магазина:\n{extra}"
        return base

    async def _call_gemini(
        self,
        system_prompt: str,
        history: list[dict[str, str]],
        user_message: str,
    ) -> str:
        model = self.config.model.strip() or "gemini-2.5-flash"
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent"
        )
        contents: list[dict] = []
        for item in history:
            role = "model" if item["role"] == "assistant" else "user"
            contents.append({"role": role, "parts": [{"text": item["content"]}]})
        contents.append({"role": "user", "parts": [{"text": user_message}]})

        payload = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": contents,
            "generationConfig": {
                "temperature": 0.4,
                "maxOutputTokens": 350,
            },
        }
        resp = await self._client.post(
            url,
            params={"key": self.config.api_key.strip()},
            json=payload,
        )
        resp.raise_for_status()
        data = resp.json()
        candidates = data.get("candidates") or []
        if not candidates:
            return ""
        parts = candidates[0].get("content", {}).get("parts") or []
        return "".join(str(p.get("text", "")) for p in parts).strip()

    async def _call_openai_compatible(
        self,
        system_prompt: str,
        history: list[dict[str, str]],
        user_message: str,
    ) -> str:
        base = self.config.base_url.rstrip("/")
        url = f"{base}/chat/completions"
        messages = [{"role": "system", "content": system_prompt}]
        messages.extend(history)
        messages.append({"role": "user", "content": user_message})

        resp = await self._client.post(
            url,
            headers={
                "Authorization": f"Bearer {self.config.api_key.strip()}",
                "Content-Type": "application/json",
            },
            json={
                "model": self.config.model.strip() or "llama-3.3-70b-versatile",
                "messages": messages,
                "temperature": 0.4,
                "max_tokens": 350,
            },
        )
        resp.raise_for_status()
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            return ""
        return str(choices[0].get("message", {}).get("content", "")).strip()
