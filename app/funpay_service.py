"""Async wrapper around funpay-sdk for categories, smart lot forms, orders, and chat."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from dataclasses import dataclass
from decimal import Decimal
import re

from bs4 import BeautifulSoup
from funpay import (
    Category,
    Currency,
    FunPayClient,
    Locale,
    LotFields,
    LotSaveError,
    LotShortcut,
    Order,
    OrderShortcut,
    OrderStatus,
    Runner,
    RunnerConfig,
)
from funpay.parsers.chats import parse_chat_messages
from funpay.parsers.lots import parse_lot_fields
from funpay.parsers.orders import parse_order_page

logger = logging.getLogger("KosellBot.FunPay")


@dataclass
class EnrichedOrder:
    """Order details enriched with real game category and short description parsed from /orders/{id}/."""

    order: Order
    game_category: str
    short_description: str
    buyer_username: str
    is_my_sale: bool = True


@dataclass
class ChatRentalContext:
    """Context extracted from /chat/?node=<chat_id> to distinguish rental buyers from other chats."""

    buyer_viewing_lot_id: int | None = None
    buyer_viewing_title: str = ""
    buyer_viewing_link: str = ""
    initiated_by_self: bool = False


_ORDER_LINK_USER_RE = re.compile(r"/users/(\d+)/")
_OFFER_ID_RE = re.compile(r"(?:offer\?id=|offer=)(\d+)")
_BUYER_LOOKING_HEADERS = (
    "покупатель смотрит",
    "buyer is viewing",
    "покупець дивиться",
)

# Preferred keywords when auto-selecting an initially empty required <select> field on FunPay.
_SELECT_PREFERRED_KEYWORDS = (
    "steam",
    "стим",
    "аренда",
    "rental",
    "pc",
    "пк",
    "аккаунт",
    "account",
    "global",
    "весь мир",
    "любой",
    "any",
    "другое",
    "other",
    "стандарт",
    "standard",
)


def _trim_title(title: str, max_len: int = 100) -> str:
    """Ensure FunPay summary title fits within FunPay's 100-char limit cleanly."""
    text = (title or "").strip()
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


def _fill_empty_selects(html: str, fields: LotFields) -> LotFields:
    """Populate required empty <select> fields on a blank FunPay offerEdit form with sensible defaults."""
    soup = BeautifulSoup(html, "html.parser")
    form = soup.select_one("form.form-offer-editor, form[action*='offerSave']")
    if form is None:
        return fields

    for select in form.select("select"):
        if select.has_attr("disabled"):
            continue
        parent = select.find_parent(class_="form-group")
        if parent is not None and "hidden" in (parent.get("class") or []):
            continue
        name = select.get("name")
        if not name or not isinstance(name, str):
            continue

        cur_val = (fields.raw_fields.get(name) or "").strip()
        if cur_val:
            continue

        valid_options: list[tuple[str, str]] = []
        for opt in select.select("option"):
            val = (opt.get("value") or "").strip()
            txt = opt.get_text(" ", strip=True).lower()
            if val:
                valid_options.append((val, txt))

        if not valid_options:
            continue

        chosen = valid_options[0][0]
        for kw in _SELECT_PREFERRED_KEYWORDS:
            matched = next((val for val, txt in valid_options if kw in txt), None)
            if matched is not None:
                chosen = matched
                break

        fields.raw_fields[name] = chosen

    # Also fill any visible required category-specific text/number inputs that are empty.
    skip_input_names = {
        "csrf_token",
        "offer_id",
        "node_id",
        "price",
        "amount",
        "secrets",
        "location",
        "deleted",
    }
    for inp in form.select("input"):
        if inp.has_attr("disabled"):
            continue
        itype = (inp.get("type") or "text").lower()
        if itype in ("hidden", "checkbox", "radio", "submit", "button", "file"):
            continue
        parent = inp.find_parent(class_="form-group")
        if parent is not None and "hidden" in (parent.get("class") or []):
            continue
        name = inp.get("name")
        if not name or not isinstance(name, str) or name in skip_input_names:
            continue
        if any(name.startswith(p) for p in ("fields[summary]", "fields[desc]", "fields[payment_msg]", "fields[images]")):
            continue
        if not (fields.raw_fields.get(name) or "").strip():
            fields.raw_fields[name] = "1" if itype == "number" else "Steam"

    return fields


class FunPayService:
    """High-level async facade over funpay-sdk for KosellRentalBot."""

    def __init__(
        self,
        golden_key: str,
        *,
        currency: str = "RUB",
        proxy: str | None = None,
        user_agent: str | None = None,
    ) -> None:
        self._golden_key = golden_key.strip()
        fp_currency = Currency.USD if currency.upper() == "USD" else Currency.RUB
        self.client = FunPayClient(
            golden_key=self._golden_key,
            locale=Locale.RU,
            currency=fp_currency,
            proxy=proxy or None,
            user_agent=user_agent or None,
        )
        self._write_lock = asyncio.Lock()
        self._bot_sent_recent: deque[tuple[str, str]] = deque(maxlen=120)
        self.username: str = ""
        self.user_id: int = 0

    async def initialize(self) -> tuple[int, str]:
        info = await self.client.initialize()
        self.user_id = info.id
        self.username = info.username
        logger.info("Авторизован в FunPay: %s (ID: %s)", self.username, self.user_id)
        return self.user_id, self.username

    async def aclose(self) -> None:
        await self.client.aclose()

    def create_runner(self, poll_interval: float = 4.0) -> Runner:
        cfg = RunnerConfig(
            poll_interval=poll_interval,
            discover_messages=True,
            discover_orders=True,
            discover_purchases=False,
            discover_balance=False,
            emit_initial_events=False,
        )
        return Runner(self.client, config=cfg)

    async def get_categories(self, *, force_refresh: bool = False) -> list[Category]:
        return await self.client.lots.get_categories(force_refresh=force_refresh)

    async def get_lot_fields(self, lot_id: int) -> LotFields:
        return await self.client.lots.get_lot_fields(lot_id)

    async def get_new_lot_fields(self, subcategory_id: int) -> LotFields:
        return await self.client.lots.get_new_lot_fields(subcategory_id)

    async def get_smart_new_lot_fields(self, subcategory_id: int) -> LotFields:
        """Fetch blank offer creation fields and prefill required empty <select> dropdowns."""
        response = await self.client.transport.request(
            "GET",
            "/lots/offerEdit",
            idempotent=True,
            params={"offer": 0, "node": subcategory_id},
        )
        fields = parse_lot_fields(response.text, 0, subcategory_id=subcategory_id)
        return _fill_empty_selects(response.text, fields)

    async def get_my_lots(self, subcategory_id: int) -> list[LotShortcut]:
        return await self.client.lots.get_my_lots(subcategory_id)

    async def save_lot(self, lot_fields: LotFields) -> None:
        async with self._write_lock:
            await self.client.lots.save_lot(lot_fields)

    async def clone_and_create_lot(
        self,
        *,
        base_fields: LotFields,
        title_ru: str,
        title_en: str,
        description_ru: str,
        description_en: str,
        price: float,
        amount: int | None,
        active: bool,
        known_lot_ids: set[int],
    ) -> int:
        """Create a lot from base_fields/template and return its newly assigned FunPay ID."""
        async with self._write_lock:
            before_lots = await self.client.lots.get_my_lots(base_fields.subcategory_id)
            before_ids = {lot.id for lot in before_lots} | set(known_lot_ids)

            cloned_raw = dict(base_fields.raw_fields)
            cloned_raw.pop("csrf_token", None)
            cloned_raw["offer_id"] = "0"

            new_fields = LotFields(
                lot_id=0,
                subcategory_id=base_fields.subcategory_id,
                raw_fields=cloned_raw,
                currency=base_fields.currency,
            )
            final_title_ru = _trim_title(title_ru)
            new_fields.title_ru = final_title_ru
            if title_en:
                new_fields.title_en = _trim_title(title_en)
            new_fields.description_ru = description_ru
            if description_en:
                new_fields.description_en = description_en
            new_fields.price = Decimal(f"{price:.2f}")
            new_fields.active = active
            new_fields.auto_delivery = False
            new_fields.deactivate_after_sale = False
            if amount is not None and "amount" in new_fields.raw_fields:
                new_fields.amount = amount

            try:
                await self.client.lots.save_lot(new_fields)
            except LotSaveError as exc:
                # Self-heal category-specific required inputs (e.g. fields[rating], fields[level], etc.)
                field_errs = getattr(exc, "field_errors", None) or {}
                fixed_any = False
                for fname in field_errs:
                    if any(fname.startswith(p) for p in ("fields[summary]", "fields[desc]", "price", "csrf_token")):
                        continue
                    cur = (new_fields.raw_fields.get(fname) or "").strip()
                    if not cur:
                        new_fields.raw_fields[fname] = "1"
                        fixed_any = True
                if not fixed_any:
                    raise
                await self.client.lots.save_lot(new_fields)

            await asyncio.sleep(0.7)
            after_lots = await self.client.lots.get_my_lots(base_fields.subcategory_id)
            created_candidates = [lot for lot in after_lots if lot.id not in before_ids]

            if len(created_candidates) == 1:
                return created_candidates[0].id

            target_norm = _normalize_text(final_title_ru)
            for lot in created_candidates:
                if _normalize_text(lot.description) == target_norm or target_norm in _normalize_text(
                    lot.description
                ):
                    return lot.id

            if created_candidates:
                return max(created_candidates, key=lambda x: x.id).id

            for lot in after_lots:
                if lot.id not in known_lot_ids and _normalize_text(lot.description) == target_norm:
                    return lot.id

            raise RuntimeError(
                f"Лот '{final_title_ru}' создан, но не удалось определить его ID в подкатегории {base_fields.subcategory_id}"
            )

    async def update_lot(
        self,
        *,
        lot_id: int,
        title_ru: str | None = None,
        title_en: str | None = None,
        description_ru: str | None = None,
        description_en: str | None = None,
        price: float | None = None,
        amount: int | None = None,
        active: bool | None = None,
        copy_extra_fields_from: LotFields | None = None,
    ) -> LotFields:
        """Fetch existing lot fields, apply updates, and save only if something changed."""
        async with self._write_lock:
            fields = await self.client.lots.get_lot_fields(lot_id)
            changed = False

            if copy_extra_fields_from is not None:
                skip_prefixes = (
                    "csrf_token",
                    "offer_id",
                    "node_id",
                    "price",
                    "amount",
                    "active",
                    "auto_delivery",
                    "deactivate_after_sale",
                    "secrets",
                    "fields[summary]",
                    "fields[desc]",
                    "fields[payment_msg]",
                )
                for k, v in copy_extra_fields_from.raw_fields.items():
                    if any(k.startswith(p) for p in skip_prefixes):
                        continue
                    if v and fields.raw_fields.get(k) != v:
                        fields.raw_fields[k] = v
                        changed = True

            if title_ru is not None:
                trimmed = _trim_title(title_ru)
                if fields.title_ru != trimmed:
                    fields.title_ru = trimmed
                    changed = True
            if title_en is not None:
                trimmed_en = _trim_title(title_en)
                if fields.title_en != trimmed_en:
                    fields.title_en = trimmed_en
                    changed = True
            if description_ru is not None and fields.description_ru != description_ru:
                fields.description_ru = description_ru
                changed = True
            if description_en is not None and fields.description_en != description_en:
                fields.description_en = description_en
                changed = True

            if price is not None:
                target_price = Decimal(f"{price:.2f}")
                if fields.price is None or abs(fields.price - target_price) >= Decimal("0.01"):
                    fields.price = target_price
                    changed = True

            if amount is not None and "amount" in fields.raw_fields and fields.amount != amount:
                fields.amount = amount
                changed = True

            if active is not None and fields.active != active:
                fields.active = active
                changed = True

            if changed:
                await self.client.lots.save_lot(fields)
                logger.info(
                    "Обновлён лот #%s (active=%s, price=%s)",
                    lot_id,
                    fields.active,
                    fields.price,
                )
            return fields

    async def set_lot_active(self, lot_id: int, active: bool) -> bool:
        async with self._write_lock:
            fields = await self.client.lots.get_lot_fields(lot_id)
            if fields.active == active:
                return False
            fields.active = active
            await self.client.lots.save_lot(fields)
            logger.info("Лот #%s -> %s", lot_id, "ВКЛЮЧЁН" if active else "ВЫКЛЮЧЕН")
            return True

    async def delete_lot(self, lot_id: int, *, subcategory_id: int | None = None) -> None:
        """Delete a lot from FunPay via deleted=1 (used when game is in cooldown / out of stock)."""
        async with self._write_lock:
            await self.client.lots.delete_lot(lot_id, subcategory_id=subcategory_id)
            logger.info("🗑️ Лот #%s удалён с витрины (игра в КД на KOSell)", lot_id)

    async def refund_order(self, order_id: str) -> None:
        """Automatically refund a paid FunPay order back to the buyer."""
        async with self._write_lock:
            await self.client.orders.refund(order_id)
            logger.info("💸 Выполнен автоматический возврат средств по заказу #%s", order_id)

    async def reply_review(self, order_id: str, text: str) -> str:
        """Reply as seller to a buyer's order review via POST /orders/review."""
        async with self._write_lock:
            res = await self.client.orders.reply_review(order_id, text)
            logger.info("⭐ Отправлен ответ на отзыв к заказу #%s", order_id)
            return res

    async def get_order(self, order_id: str) -> Order:
        return await self.client.orders.get_order(order_id)

    async def get_active_sales(self) -> list[OrderShortcut]:
        page = await self.client.orders.get_sales(include_closed=False)
        return list(page.orders)

    async def get_order_enriched(self, order_id: str) -> EnrichedOrder:
        """Fetch /orders/{id}/ once and extract real Game, Short Description, Buyer, and Order model."""
        response = await self.client.transport.request(
            "GET",
            f"/orders/{order_id}/",
            idempotent=True,
        )
        html = response.text
        order = parse_order_page(html, order_id)

        soup = BeautifulSoup(html, "html.parser")
        game_cat = ""
        short_desc = ""
        for item in soup.select(".param-item"):
            h = item.select_one("h5")
            v = item.select_one("div")
            if not h or not v:
                continue
            key = h.get_text(" ", strip=True).lower()
            val = v.get_text(" ", strip=True)
            if key in ("игра", "game", "гра"):
                game_cat = val
            elif any(k in key for k in ("краткое описание", "short description", "короткий опис")):
                short_desc = val

        buyer_name = order.buyer_username or ""
        if not buyer_name:
            chat_hdr = soup.select_one(".chat-header .media-user-name a, .order-header a[href*='/users/']")
            if chat_hdr is not None:
                buyer_name = chat_hdr.get_text(" ", strip=True)

        is_my_sale = True
        if order.seller_id is not None and self.user_id:
            is_my_sale = order.seller_id == self.user_id
        elif self.username and buyer_name and buyer_name.strip().lower() == self.username.strip().lower():
            is_my_sale = False
        else:
            btn_texts = " ".join(
                b.get_text(" ", strip=True).lower() for b in soup.select("button, .btn")
            )
            if "подтвердить выполнение заказа" in btn_texts and "вернуть деньги" not in btn_texts:
                is_my_sale = False

        return EnrichedOrder(
            order=order,
            game_category=game_cat,
            short_description=short_desc,
            buyer_username=buyer_name,
            is_my_sale=is_my_sale,
        )

    async def send_message(self, chat_id: int | str, text: str) -> None:
        self._bot_sent_recent.append((str(chat_id), (text or "").strip()))
        await self.client.chats.send_message(chat_id, text)

    def was_sent_by_bot(self, chat_id: int | str, text: str) -> bool:
        key = (str(chat_id), (text or "").strip())
        return key in self._bot_sent_recent

    async def get_chat_rental_context(self, chat_id: int | str) -> ChatRentalContext:
        """Inspect /chat/?node=<chat_id> for 'Покупатель смотрит' lot banner and who initiated the dialog."""
        response = await self.client.transport.request(
            "GET",
            "/chat/",
            idempotent=True,
            params={"node": chat_id},
        )
        html = response.text
        soup = BeautifulSoup(html, "html.parser")

        lot_id: int | None = None
        lot_title = ""
        lot_link = ""

        for item in soup.select(".chat-detail-list .param-item"):
            classes = item.get("class") or []
            if "hidden" in classes:
                continue
            h5 = item.select_one("h5")
            if h5 is None:
                continue
            header_txt = h5.get_text(" ", strip=True).lower()
            if not any(hdr in header_txt for hdr in _BUYER_LOOKING_HEADERS):
                continue
            a_tag = item.select_one("a[href]")
            if a_tag is not None:
                href = (a_tag.get("href") or "").strip()
                lot_link = href
                lot_title = a_tag.get_text(" ", strip=True)
                m = _OFFER_ID_RE.search(href)
                if m:
                    lot_id = int(m.group(1))
                break

        initiated_by_self = False
        if self.user_id:
            try:
                parsed_msgs = parse_chat_messages(html, chat_id)
                non_sys = [m for m in parsed_msgs if not m.is_system and m.author_id]
                if non_sys and non_sys[0].author_id == self.user_id:
                    initiated_by_self = True
            except Exception:
                pass

        return ChatRentalContext(
            buyer_viewing_lot_id=lot_id,
            buyer_viewing_title=lot_title,
            buyer_viewing_link=lot_link,
            initiated_by_self=initiated_by_self,
        )

    async def resolve_buyer_chat_id(
        self,
        *,
        chat_id: int | str | None,
        buyer_id: int | None,
    ) -> int | str | None:
        if chat_id is not None:
            return chat_id
        if buyer_id is not None:
            chat = await self.client.chats.get_chat_by_user(buyer_id)
            return chat.id
        return None


def _normalize_text(text: str) -> str:
    return " ".join((text or "").lower().split())
