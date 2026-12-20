"""Core KosellRentalBot engine: template/base lot sync (1/3/6/12/24/48/96h), stock toggle, orders & Guard."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone

from funpay import LotFields, Message, MessageType, NewMessageEvent, NewOrderEvent, Order, OrderStatus

from app.ai_responder import AIResponder
from app.balance_monitor import BalanceMonitor
from app.category_matcher import (
    FunPayCategoryIndex,
    extract_duration_hours_from_text,
    match_order_text_to_kosell_product,
)
from app.config import BotConfig, GameLotMapping, MarkupItemConfig
from app.funpay_service import ChatRentalContext, FunPayService
from app.kosell_client import KOSellAPIError, KOSellClient, KOSellProduct
from app.pricing import (
    ALL_DURATIONS,
    BASE_DURATION,
    EMOJI_POOL,
    calculate_selling_price,
    format_hours_ru,
    format_price,
    render_lot_text,
)
from app.storage import BotStorage, ManagedLotRecord, RentalOrderRecord

logger = logging.getLogger("KosellBot.RentalManager")

_GUARD_CMD_RE = re.compile(
    r"^\s*(?:[!/.]?\s*(?:код|code|guard|стим\s*гвард|steam\s*guard|гвард|код\s*стим|код\s*steam)|"
    r"(?:дай|пришли|скинь|можно|нужен)\s+код(?:\s+(?:стим|steam|гвард|guard))?)\s*[!?.]*\s*$",
    re.IGNORECASE,
)
_ROCKSTAR_CMD_RE = re.compile(
    r"^\s*[!/.]?\s*(?:rockstar|рокстар)(?:\s+код|\s+code)?\s*[!?.]*\s*$",
    re.IGNORECASE,
)
_CREDS_CMD_RE = re.compile(
    r"^\s*[!/.]\s*(?:данные|логин|пароль|аккаунт|data|login|creds)\s*[!?.]*\s*$",
    re.IGNORECASE,
)
_EXTEND_PLUS_RE = re.compile(r"^\s*(?:\+|да|yes|хочу|продлить|продлеваю)\s*[!?.]*\s*$", re.IGNORECASE)
_EXTEND_EXPLICIT_RE = re.compile(r"^\s*[!/.]?\s*(?:продлить|extend|продление)\s*[!?.]*\s*$", re.IGNORECASE)
_RENTAL_HINT_RE = re.compile(r"(?:аренд|rent|аккаунт|steam|стим)", re.IGNORECASE)
_STRICT_RENTAL_LOT_RE = re.compile(r"(?:аренд|rental|\brent\b|продление|на\s+\d+\s*час)", re.IGNORECASE)
_NON_STEAM_RENTAL_EXCLUDE_RE = re.compile(
    r"(?:standoff|bluestacks|блюстакс|\bmacro\b|макрос|brawl\s*stars|pubg\s*mobile|"
    r"free\s*fire|roblox|роблокс|genshin|honkai|valorant|fortnite|minecraft)",
    re.IGNORECASE,
)
_DURATION_EXTRACT_RE = re.compile(
    r"(?<!\d)(96|48|24|12|6|3|1)\s*(?:час(?:а|ов)?|ч\.?|hours?|h\.?)(?!\w)",
    re.IGNORECASE,
)

ORDER_COMPLETED_PROMPT_TEXT = (
    "Заказ выполнен. Пожалуйста, зайдите в раздел «Покупки», выберите его в списке "
    "и нажмите кнопку «Подтвердить выполнение заказа»."
)
ORDER_CONFIRMED_REVIEW_ASK_TEXT = "можешь оставить отзыв пожалуйста,дам подгон"
ORDER_REVIEW_GIFT_TEXT = (
    "https://docs.google.com/document/d/110B3JAbKHUc1QVQ2wMWSvVAg2F0loUjWyCIFcVraMvk/edit?usp=sharing\n"
    "- твой подарок :)"
)

_LOT_LIMIT_ERROR_MARKERS = (
    "много предложений",
    "лимит предложений",
    "too many offers",
    "lot editor form not found",
)


def _is_lot_limit_error(exc: BaseException) -> bool:
    combined = f"{exc} {getattr(exc, 'field_errors', '')}".lower()
    return any(m in combined for m in _LOT_LIMIT_ERROR_MARKERS)


def _norm(text: str) -> str:
    return " ".join((text or "").lower().split())


def _hash_base_lot(
    title_ru: str,
    title_en: str,
    desc_ru: str,
    desc_en: str,
    raw_fields: dict[str, str],
) -> str:
    skip = (
        "csrf_token",
        "offer_id",
        "price",
        "amount",
        "active",
        "auto_delivery",
        "deactivate_after_sale",
        "secrets",
    )
    filtered = {k: v for k, v in sorted(raw_fields.items()) if not any(k.startswith(p) for p in skip)}
    blob = json.dumps(
        {
            "t_ru": title_ru,
            "t_en": title_en,
            "d_ru": desc_ru,
            "d_en": desc_en,
            "extra": filtered,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


_MSK_TZ = timezone(timedelta(hours=3))


def _parse_iso_utc(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _format_expiry(expires_at: str) -> str:
    dt_utc = _parse_iso_utc(expires_at)
    if dt_utc is None:
        return expires_at or "по таймеру аренды"
    dt_msk = dt_utc.astimezone(_MSK_TZ)
    return dt_msk.strftime("%d.%m.%Y %H:%M МСК")


class RentalManager:
    """Orchestrates template & base-lot syncing, availability toggling, and automated order delivery."""

    def __init__(
        self,
        config: BotConfig,
        kosell: KOSellClient,
        funpay: FunPayService,
        storage: BotStorage,
        balance_monitor: BalanceMonitor,
        ai_responder: AIResponder,
        *,
        notify_seller,
        stop_event: asyncio.Event | None = None,
    ) -> None:
        self.config = config
        self.kosell = kosell
        self.funpay = funpay
        self.storage = storage
        self.balance_monitor = balance_monitor
        self.ai_responder = ai_responder
        self._notify_seller = notify_seller
        self._stop_event = stop_event or asyncio.Event()

        self._sync_lock = asyncio.Lock()
        self._order_locks: dict[str, asyncio.Lock] = {}
        self._products_cache: dict[int, KOSellProduct] = {}
        self._products_list_cache: list[KOSellProduct] = []
        self._products_fetched_at: float = 0.0
        self._chat_context_cache: dict[str, tuple[float, ChatRentalContext]] = {}
        self._verified_rental_chats: dict[str, float] = {}
        self._seller_outgoing_chats: set[str] = set()
        self._lot_cap_reached_until: float = 0.0
        self._prompt_lock = asyncio.Lock()
        self.last_sync_at: float | None = None
        self.last_sync_summary: str = "Ещё не выполнялась"

    # ---------- Helpers ----------

    def _active_durations(self) -> tuple[int, ...]:
        configured = [h for h in self.config.template.durations if h in ALL_DURATIONS]
        return tuple(sorted(set(configured))) if configured else (3, 6, 12, 24, 48, 96)

    def _get_markup_for(self, mapping: GameLotMapping, hours: int) -> MarkupItemConfig:
        key = str(hours)
        if mapping.custom_markups and key in mapping.custom_markups:
            return mapping.custom_markups[key]
        return self.config.pricing.markups[key]

    def build_catalog_context_for_ai(self) -> str:
        """Build concise text catalog of managed games, prices and availability for the AI responder."""
        lines: list[str] = []
        seen_groups: set[int] = set()
        for rec in self.storage.get_all_managed_lots():
            if rec.base_lot_id in seen_groups:
                continue
            seen_groups.add(rec.base_lot_id)
            group = self.storage.get_lot_group(rec.base_lot_id)
            lots = self.storage.get_managed_lots_for_base(rec.base_lot_id)
            name = (group or {}).get("game_name") or f"Игра #{abs(rec.base_lot_id)}"
            parts: list[str] = []
            for h in ALL_DURATIONS:
                item = lots.get(h)
                if not item:
                    continue
                status = "в наличии" if item.last_active else "нет в наличии"
                price_str = f"{format_price(item.last_price)} ₽" if item.last_price else "?"
                parts.append(f"{format_hours_ru(h)}: {price_str} ({status})")
            if parts:
                lines.append(f"- {name}: " + ", ".join(parts))
        return "\n".join(lines[:40])

    async def _fetch_products_map(self) -> tuple[dict[int, KOSellProduct], list[KOSellProduct]]:
        products = await self.kosell.list_products(currency=self.config.balance.currency)
        by_id = {p.id: p for p in products}
        self._products_cache = by_id
        self._products_list_cache = list(products)
        self._products_fetched_at = time.time()
        return by_id, products

    async def _get_products_for_order_match(self) -> list[KOSellProduct]:
        if self._products_list_cache and (time.time() - self._products_fetched_at) < 180.0:
            return self._products_list_cache
        _, products = await self._fetch_products_map()
        return products

    @staticmethod
    def _resolve_product(
        mapping: GameLotMapping,
        by_id: dict[int, KOSellProduct],
        all_products: list[KOSellProduct],
    ) -> KOSellProduct | None:
        if mapping.kosell_product_id is not None:
            return by_id.get(mapping.kosell_product_id)

        query = (mapping.kosell_search or mapping.name or "").strip().lower()
        if not query:
            return None

        for p in all_products:
            if p.name.strip().lower() == query:
                return p
        for p in all_products:
            if query in p.name.strip().lower():
                return p
        return None

    async def _load_fields_for_subcategory(
        self,
        subcategory_id: int,
        cache: dict[int, LotFields],
        fixed_template_fields: LotFields | None,
    ) -> LotFields:
        if fixed_template_fields is not None and fixed_template_fields.subcategory_id == subcategory_id:
            return fixed_template_fields
        if subcategory_id not in cache:
            if hasattr(self.funpay, "get_smart_new_lot_fields"):
                cache[subcategory_id] = await self.funpay.get_smart_new_lot_fields(subcategory_id)
            else:
                cache[subcategory_id] = await self.funpay.get_new_lot_fields(subcategory_id)
        return cache[subcategory_id]

    async def _load_funpay_category_index(self) -> FunPayCategoryIndex | None:
        if not hasattr(self.funpay, "get_categories"):
            return None
        try:
            categories = await self.funpay.get_categories()
            return FunPayCategoryIndex(categories)
        except Exception as exc:
            logger.warning("Не удалось загрузить категории FunPay: %s", exc)
            return None

    # ---------- Bulk Lot Control (used by BalanceMonitor & Telegram) ----------

    async def disable_all_managed_lots(self, *, reason_balance: bool = True) -> int:
        """Deactivate all managed FunPay lots immediately."""
        if self.config.freeze_lot_changes:
            logger.info("Изменение лотов отключено (freeze_lot_changes=True) — пропуск disable_all_managed_lots.")
            return 0
        changed = 0
        for rec in self.storage.get_all_managed_lots():
            try:
                was_changed = await self.funpay.set_lot_active(rec.funpay_lot_id, False)
                if was_changed:
                    changed += 1
                self.storage.upsert_managed_lot(
                    base_lot_id=rec.base_lot_id,
                    hours=rec.hours,
                    funpay_lot_id=rec.funpay_lot_id,
                    kosell_product_id=rec.kosell_product_id,
                    subcategory_id=rec.subcategory_id,
                    rendered_title_ru=rec.rendered_title_ru,
                    rendered_title_en=rec.rendered_title_en,
                    last_price=rec.last_price,
                    last_active=False,
                    disabled_by_balance=reason_balance or rec.disabled_by_balance,
                    disabled_by_stock=rec.disabled_by_stock,
                )
            except Exception as exc:
                logger.error("Ошибка отключения лота #%s: %s", rec.funpay_lot_id, exc)
        return changed

    async def enable_eligible_lots(self) -> int:
        """Re-sync and enable lots whose KOSell game is available (when balance is not locked)."""
        if self.balance_monitor.is_locked:
            return 0
        summary = await self.sync_all_games()
        return summary.get("activated", 0)

    # ---------- Full Lot Synchronization ----------

    async def sync_all_games(self) -> dict[str, int]:
        """Synchronize every configured (or all KOSell) game across configured rental durations."""
        async with self._sync_lock:
            stats = {"games": 0, "created": 0, "updated": 0, "activated": 0, "deactivated": 0, "errors": 0}
            if self.config.freeze_lot_changes:
                self.last_sync_at = time.time()
                self.last_sync_summary = "Добавление и удаление лотов отключено (ждём снятия лимита «Много предложений»)"
                return stats

            try:
                by_id, all_products = await self._fetch_products_map()
            except Exception as exc:
                logger.error("Не удалось загрузить каталог игр KOSell: %s", exc)
                stats["errors"] += 1
                self.last_sync_summary = f"Ошибка KOSell API: {exc}"
                return stats

            # Build FunPay category index when auto-matching or filtering to FunPay-only games.
            tpl = self.config.template
            cat_index: FunPayCategoryIndex | None = None
            if tpl.category_mode == "auto_per_game" or tpl.only_funpay_category_games:
                cat_index = await self._load_funpay_category_index()

            # Build list of mappings to process: explicit config.games + optionally all eligible KOSell games.
            mappings: list[GameLotMapping] = [g for g in self.config.games if g.enabled]
            if tpl.enabled and tpl.auto_all_available_games:
                existing_pids = {g.kosell_product_id for g in mappings if g.kosell_product_id is not None}
                for p in all_products:
                    if p.id in existing_pids:
                        continue
                    if not p.is_available and self.storage.get_lot_group(-p.id) is None:
                        continue

                    matched = (
                        cat_index.match_game(p.name, tpl.preferred_subcategory)
                        if cat_index is not None
                        else None
                    )
                    if tpl.only_funpay_category_games and cat_index is not None and matched is None:
                        continue

                    mappings.append(
                        GameLotMapping(
                            name=p.name,
                            base_lot_id=0,
                            kosell_product_id=p.id,
                            kosell_search=p.name,
                            funpay_category_id=matched.category.id if matched else tpl.category_id,
                            funpay_category_name=matched.category.name if matched else "",
                            funpay_subcategory_id=matched.subcategory.id if matched else tpl.subcategory_id,
                            funpay_subcategory_name=matched.subcategory.name if matched else "",
                            enabled=True,
                            lot_amount=tpl.default_lot_amount,
                        )
                    )

            if not mappings:
                self.last_sync_at = time.time()
                self.last_sync_summary = "Не выбраны игры (выберите их во вкладке «Шаблон и Игры»)"
                return stats

            # Optional explicit template offer fields (if user provided template_lot_id).
            fixed_template_fields: LotFields | None = None
            if tpl.template_lot_id and tpl.template_lot_id > 0:
                try:
                    fixed_template_fields = await self.funpay.get_lot_fields(tpl.template_lot_id)
                except Exception as exc:
                    logger.warning("Не удалось загрузить лот-образец #%s: %s", tpl.template_lot_id, exc)

            template_fields_cache: dict[int, LotFields] = {}
            subcat_lots_cache: dict[int, list] = {}
            balance_locked = self.balance_monitor.is_locked

            # Phase 0: Delete all managed template lots whose KOSell game is currently in cooldown (0 accounts)
            # FIRST so their slots (< 500 FunPay limit) free up immediately for games coming back in stock!
            if not balance_locked:
                managed_pids = sorted(
                    {
                        rec.kosell_product_id
                        for rec in self.storage.get_all_managed_lots()
                        if rec.base_lot_id < 0 and rec.kosell_product_id > 0
                    }
                )
                for pid in managed_pids:
                    if self._stop_event.is_set():
                        break
                    p_obj = by_id.get(pid)
                    if p_obj is None or not p_obj.is_available:
                        removed = await self._delete_lots_for_product(pid)
                        stats["deactivated"] += removed

            lot_limit_hit = time.monotonic() < self._lot_cap_reached_until
            for mapping in mappings:
                if self._stop_event.is_set():
                    logger.info("Синхронизация прервана по запросу остановки.")
                    break
                product = self._resolve_product(mapping, by_id, all_products)
                try:
                    if mapping.base_lot_id > 0:
                        stats["games"] += 1
                        await self._sync_from_base_lot(
                            mapping=mapping,
                            product=product,
                            balance_locked=balance_locked,
                            stats=stats,
                            subcat_lots_cache=subcat_lots_cache,
                        )
                        continue

                    # Resolve product ID and existing managed lots for this game
                    pid_for_check = product.id if product else (mapping.kosell_product_id or 0)
                    existing_for_game = (
                        self.storage.get_managed_lots_for_base(-pid_for_check)
                        if pid_for_check
                        else {}
                    )

                    # If game is in cooldown / out of stock on KOSell (0 available accounts),
                    # DELETE its existing lots from FunPay immediately (frees 500-lot cap slots too!).
                    # When accounts become available again, sync will automatically re-create them!
                    if (product is None or not product.is_available) and not balance_locked:
                        if existing_for_game and pid_for_check:
                            stats["games"] += 1
                            removed = await self._delete_lots_for_product(pid_for_check)
                            stats["deactivated"] += removed
                        continue

                    # Resolve target FunPay subcategory for this game.
                    game_title = (product.name if product else "") or mapping.name or mapping.kosell_search
                    target_subcat_id: int | None = None

                    if tpl.category_mode == "auto_per_game":
                        if mapping.funpay_subcategory_id:
                            target_subcat_id = mapping.funpay_subcategory_id
                        elif cat_index is not None:
                            matched = cat_index.match_game(game_title, tpl.preferred_subcategory)
                            if matched is not None:
                                target_subcat_id = matched.subcategory.id
                        if target_subcat_id is None and not tpl.only_funpay_category_games:
                            target_subcat_id = (
                                fixed_template_fields.subcategory_id
                                if fixed_template_fields is not None
                                else tpl.subcategory_id
                            )
                    else:
                        if tpl.only_funpay_category_games and cat_index is not None:
                            if cat_index.match_game(game_title, tpl.preferred_subcategory) is None:
                                logger.debug("Пропуск '%s': нет отдельной категории на FunPay.", game_title)
                                continue
                        target_subcat_id = (
                            mapping.funpay_subcategory_id
                            or (
                                fixed_template_fields.subcategory_id
                                if fixed_template_fields is not None
                                else tpl.subcategory_id
                            )
                        )

                    if not target_subcat_id:
                        logger.info(
                            "Пропуск игры '%s': нет подходящей категории/подкатегории на FunPay.",
                            game_title,
                        )
                        continue

                    # If FunPay 500-lot account limit was reached, skip creating brand-new games silently,
                    # BUT still sync stock/prices of all ALREADY-CREATED managed lots!
                    pid_for_check = product.id if product else (mapping.kosell_product_id or 0)
                    existing_for_game = (
                        self.storage.get_managed_lots_for_base(-pid_for_check)
                        if pid_for_check
                        else {}
                    )
                    if lot_limit_hit and not existing_for_game:
                        continue

                    stats["games"] += 1
                    game_template_fields: LotFields | None = None
                    if not lot_limit_hit:
                        try:
                            game_template_fields = await self._load_fields_for_subcategory(
                                target_subcat_id,
                                template_fields_cache,
                                fixed_template_fields,
                            )
                        except Exception as exc:
                            if _is_lot_limit_error(exc):
                                lot_limit_hit = True
                                self._lot_cap_reached_until = time.monotonic() + 1800.0
                                logger.info(
                                    "ℹ️ FunPay сообщил о лимите лотов («Много предложений») — "
                                    "добавление новых лотов остановлено, синхронизация текущих лотов продолжается."
                                )
                            else:
                                raise

                    if game_template_fields is None:
                        if not existing_for_game:
                            continue
                        first_existing = next(iter(existing_for_game.values()))
                        game_template_fields = await self.funpay.get_lot_fields(first_existing.funpay_lot_id)

                    created_stopped = await self._sync_from_template(
                        mapping=mapping,
                        product=product,
                        template_fields=game_template_fields,
                        balance_locked=balance_locked,
                        stats=stats,
                        subcat_lots_cache=subcat_lots_cache,
                        allow_create_new=not lot_limit_hit,
                    )
                    if created_stopped:
                        lot_limit_hit = True
                except Exception as exc:
                    stats["errors"] += 1
                    logger.exception(
                        "Ошибка синхронизации игры '%s' (product_id=%s, base_lot_id=%s): %s",
                        mapping.name or mapping.kosell_search,
                        mapping.kosell_product_id,
                        mapping.base_lot_id,
                        exc,
                    )

            self.last_sync_at = time.time()
            self.last_sync_summary = (
                f"Игр: {stats['games']}, создано: {stats['created']}, "
                f"обновлено: {stats['updated']}, вкл: {stats['activated']}, "
                f"выкл: {stats['deactivated']}, ошибок: {stats['errors']}"
            )
            logger.info("Синхронизация завершена: %s", self.last_sync_summary)
            return stats

    async def _get_subcat_lots_cached(
        self, subcategory_id: int, cache: dict[int, list]
    ) -> list:
        if subcategory_id not in cache:
            cache[subcategory_id] = await self.funpay.get_my_lots(subcategory_id)
        return cache[subcategory_id]

    async def _quote_durations(
        self,
        product: KOSellProduct | None,
        durations: tuple[int, ...],
        game_name: str,
    ) -> tuple[dict[int, float], dict[int, bool]]:
        currency = self.config.balance.currency
        quotes: dict[int, float] = {}
        available: dict[int, bool] = {}

        for h in durations:
            if self._stop_event.is_set():
                break
            if product is None or not product.is_available:
                available[h] = False
                continue
            if h < product.min_hours or h > product.max_hours:
                available[h] = False
                continue
            try:
                quote = await self.kosell.calculate_price(product.id, h)
                quotes[h] = quote.for_currency(currency)
                available[h] = True
                # Gentle pacing keeps us well below KOSell's 300 req/min rate limit
                await asyncio.sleep(0.18)
            except KOSellAPIError as exc:
                logger.warning(
                    "KOSell calculate-price для %s (%dч) вернул ошибку: %s",
                    game_name,
                    h,
                    exc.message,
                )
                available[h] = False
        return quotes, available

    async def _sync_from_template(
        self,
        *,
        mapping: GameLotMapping,
        product: KOSellProduct | None,
        template_fields: LotFields,
        balance_locked: bool,
        stats: dict[str, int],
        subcat_lots_cache: dict[int, list],
        allow_create_new: bool = True,
    ) -> bool:
        """Create and sync lots for every selected duration. Returns True if FunPay hit 'Много предложений'."""
        product_id = product.id if product else (mapping.kosell_product_id or 0)
        if product_id <= 0:
            logger.warning("Игра '%s' не найдена на KOSell — пропуск.", mapping.name or mapping.kosell_search)
            return False

        group_key = -product_id  # negative key distinguishes template-created groups from base_lot_id groups
        existing_lots = self.storage.get_managed_lots_for_base(group_key)
        game_name = (product.name if product else "") or mapping.name or f"Игра #{product_id}"
        durations = self._active_durations()
        tpl = self.config.template

        quotes, duration_available = await self._quote_durations(product, durations, game_name)

        # Always inspect seller's existing lots in this subcategory when adopting/creating
        # so we NEVER duplicate lots the seller already listed manually or in a previous run.
        subcat_lots = await self._get_subcat_lots_cached(
            template_fields.subcategory_id, subcat_lots_cache
        )
        known_ids = {rec.funpay_lot_id for rec in self.storage.get_all_managed_lots()}
        if tpl.template_lot_id:
            known_ids.add(tpl.template_lot_id)

        game_norm = _norm(game_name)

        lot_cap_hit_here = False
        for h in durations:
            if self._stop_event.is_set():
                return lot_cap_hit_here
            is_duration_in_stock = duration_available.get(h, False)
            should_active = (not balance_locked) and is_duration_in_stock
            cost = quotes.get(h)
            rec = existing_lots.get(h)

            # If this duration is in cooldown / unavailable on KOSell (and not just balance-locked),
            # DELETE the existing FunPay lot so it disappears while in cooldown and gets re-created once available!
            if not is_duration_in_stock and not balance_locked:
                if rec is not None:
                    await self._delete_single_managed_lot(rec)
                    stats["deactivated"] += 1
                continue

            if cost is not None:
                effective_price = calculate_selling_price(
                    cost,
                    self._get_markup_for(mapping, h).to_rule(),
                    min_profit=self.config.pricing.min_profit,
                    round_step=self.config.pricing.round_step,
                    manual_multiplier=1.0,
                    funpay_fee_percent=self.config.pricing.funpay_fee_percent,
                )
            elif rec is not None and rec.last_price is not None:
                effective_price = rec.last_price
            else:
                continue

            lot_emoji = self.storage.get_or_assign_lot_emoji(f"{group_key}:{h}", EMOJI_POOL)

            title_ru = render_lot_text(
                tpl.title_template_ru,
                h,
                game_name=game_name,
                price=effective_price,
                emoji=lot_emoji,
                lang="ru",
                ensure_duration=True,
            )
            title_en = render_lot_text(
                tpl.title_template_en,
                h,
                game_name=game_name,
                price=effective_price,
                emoji=lot_emoji,
                lang="en",
                ensure_duration=bool(tpl.title_template_en),
            )
            desc_ru = render_lot_text(
                tpl.description_template_ru,
                h,
                game_name=game_name,
                price=effective_price,
                emoji=lot_emoji,
                lang="ru",
                ensure_duration=False,
            )
            desc_en = render_lot_text(
                tpl.description_template_en,
                h,
                game_name=game_name,
                price=effective_price,
                emoji=lot_emoji,
                lang="en",
                ensure_duration=False,
            )

            # Anti-duplicate check: adopt ANY existing lot the seller already listed for (game, hours)!
            if rec is None and subcat_lots:
                target_norm = _norm(title_ru)
                adopted_cand = None
                for cand in subcat_lots:
                    if cand.id in known_ids:
                        continue
                    cand_desc = cand.description or ""
                    cand_norm = _norm(cand_desc)
                    if cand_norm == target_norm:
                        adopted_cand = cand
                        break
                    cand_h = extract_duration_hours_from_text(cand_desc)
                    if cand_h == h:
                        # Inside a per-game FunPay category (or when game name appears in title),
                        # matching duration means the seller already listed this duration!
                        if (
                            game_norm in cand_norm
                            or tpl.category_mode == "auto_per_game"
                            or "fr3akk" in cand_norm
                        ):
                            adopted_cand = cand
                            break

                if adopted_cand is not None:
                    logger.info(
                        "Найден уже выставленный лот #%s для '%s' (%s) — не дублирую, беру под управление.",
                        adopted_cand.id,
                        game_name,
                        format_hours_ru(h),
                    )
                    rec = ManagedLotRecord(
                        base_lot_id=group_key,
                        hours=h,
                        funpay_lot_id=adopted_cand.id,
                        kosell_product_id=product_id,
                        subcategory_id=template_fields.subcategory_id,
                        rendered_title_ru=adopted_cand.description or title_ru,
                        rendered_title_en=title_en,
                        last_price=float(adopted_cand.price),
                        last_active=True,
                        disabled_by_balance=False,
                        disabled_by_stock=False,
                        updated_at=time.time(),
                    )
                    known_ids.add(adopted_cand.id)

            if rec is None:
                if not allow_create_new or lot_cap_hit_here:
                    continue
                try:
                    new_lot_id = await self.funpay.clone_and_create_lot(
                        base_fields=template_fields,
                        title_ru=title_ru,
                        title_en=title_en,
                        description_ru=desc_ru,
                        description_en=desc_en,
                        price=effective_price,
                        amount=mapping.lot_amount,
                        active=should_active,
                        known_lot_ids=known_ids,
                    )
                except Exception as exc:
                    if _is_lot_limit_error(exc):
                        lot_cap_hit_here = True
                        self._lot_cap_reached_until = time.monotonic() + 1800.0
                        logger.info(
                            "ℹ️ FunPay сообщил «Много предложений» при добавлении '%s' — "
                            "прекращаю попытки добавлять новые лоты.",
                            game_name,
                        )
                        break
                    field_errs = getattr(exc, "field_errors", None)
                    logger.error(
                        "Не удалось создать лот '%s' (%s) в node=%s: %s (fields=%s)",
                        game_name,
                        format_hours_ru(h),
                        template_fields.subcategory_id,
                        exc,
                        field_errs,
                    )
                    stats["errors"] += 1
                    break
                known_ids.add(new_lot_id)
                stats["created"] += 1
                logger.info(
                    "Создан лот #%s [%s]: %s (%s) — %s %s",
                    new_lot_id,
                    lot_emoji,
                    game_name,
                    format_hours_ru(h),
                    format_price(effective_price),
                    self.balance_monitor.currency_symbol,
                )
                self.storage.upsert_managed_lot(
                    base_lot_id=group_key,
                    hours=h,
                    funpay_lot_id=new_lot_id,
                    kosell_product_id=product_id,
                    subcategory_id=template_fields.subcategory_id,
                    rendered_title_ru=title_ru,
                    rendered_title_en=title_en,
                    last_price=effective_price,
                    last_active=should_active,
                    disabled_by_balance=balance_locked,
                    disabled_by_stock=not duration_available.get(h, False),
                )
            else:
                # Skip unnecessary FunPay HTTP edit if already in sync (same title, price, active state)
                needs_update = (
                    rec.rendered_title_ru != title_ru
                    or rec.last_active != should_active
                    or rec.last_price is None
                    or abs(float(rec.last_price) - float(effective_price)) >= 0.01
                )
                if not needs_update:
                    continue

                prev_active = rec.last_active
                updated = await self.funpay.update_lot(
                    lot_id=rec.funpay_lot_id,
                    title_ru=title_ru,
                    title_en=title_en if tpl.title_template_en else None,
                    description_ru=desc_ru,
                    description_en=desc_en if tpl.description_template_en else None,
                    price=effective_price,
                    amount=mapping.lot_amount if should_active else None,
                    active=should_active,
                    copy_extra_fields_from=template_fields,
                )
                stats["updated"] += 1
                if prev_active != updated.active:
                    if updated.active:
                        stats["activated"] += 1
                    else:
                        stats["deactivated"] += 1
                self.storage.upsert_managed_lot(
                    base_lot_id=group_key,
                    hours=h,
                    funpay_lot_id=rec.funpay_lot_id,
                    kosell_product_id=product_id,
                    subcategory_id=updated.subcategory_id,
                    rendered_title_ru=title_ru,
                    rendered_title_en=title_en,
                    last_price=effective_price,
                    last_active=updated.active,
                    disabled_by_balance=balance_locked,
                    disabled_by_stock=not duration_available.get(h, False),
                )

        self.storage.upsert_lot_group(
            base_lot_id=group_key,
            kosell_product_id=product_id,
            game_name=game_name,
            subcategory_id=template_fields.subcategory_id,
            base_title_ru=tpl.title_template_ru,
            base_title_en=tpl.title_template_en,
            base_desc_ru=tpl.description_template_ru,
            base_desc_en=tpl.description_template_en,
            base_content_hash=_hash_base_lot(
                tpl.title_template_ru,
                tpl.title_template_en,
                tpl.description_template_ru,
                tpl.description_template_en,
                template_fields.raw_fields,
            ),
            last_bot_base_price=None,
            manual_price_multiplier=1.0,
        )
        return lot_cap_hit_here

    async def _sync_from_base_lot(
        self,
        *,
        mapping: GameLotMapping,
        product: KOSellProduct | None,
        balance_locked: bool,
        stats: dict[str, int],
        subcat_lots_cache: dict[int, list],
    ) -> None:
        """Legacy/base-lot mode: 1-hour base lot on FunPay -> auto-sync derived durations."""
        base_fields = await self.funpay.get_lot_fields(mapping.base_lot_id)
        existing_group = self.storage.get_lot_group(mapping.base_lot_id)
        existing_lots = self.storage.get_managed_lots_for_base(mapping.base_lot_id)

        game_name = (
            (product.name if product else "")
            or mapping.name
            or (existing_group["game_name"] if existing_group else "")
            or f"Игра #{mapping.base_lot_id}"
        )
        product_id = (
            product.id
            if product
            else (
                mapping.kosell_product_id
                or (existing_group["kosell_product_id"] if existing_group else 0)
            )
        )

        active_durations = tuple(sorted(set(self._active_durations()) | {BASE_DURATION}))
        derived_durations = tuple(h for h in active_durations if h != BASE_DURATION)

        quotes, duration_available = await self._quote_durations(product, active_durations, game_name)

        manual_multiplier = (
            float(existing_group["manual_price_multiplier"]) if existing_group else 1.0
        )
        base_kosell_cost = quotes.get(BASE_DURATION)
        current_fp_base_price = float(base_fields.price) if base_fields.price is not None else None

        if base_kosell_cost is not None:
            default_base_price = calculate_selling_price(
                base_kosell_cost,
                self._get_markup_for(mapping, BASE_DURATION).to_rule(),
                min_profit=self.config.pricing.min_profit,
                round_step=self.config.pricing.round_step,
                manual_multiplier=1.0,
                funpay_fee_percent=self.config.pricing.funpay_fee_percent,
            )
            last_bot_base_price = (
                existing_group["last_bot_base_price"] if existing_group else None
            )
            if (
                last_bot_base_price is not None
                and current_fp_base_price is not None
                and abs(current_fp_base_price - float(last_bot_base_price)) >= 0.5
                and default_base_price > 0
            ):
                manual_multiplier = max(0.5, min(5.0, current_fp_base_price / default_base_price))

        target_prices: dict[int, float | None] = {}
        for h in active_durations:
            cost = quotes.get(h)
            if cost is not None:
                if h == BASE_DURATION and not self.config.pricing.sync_base_lot_price_to_kosell:
                    target_prices[h] = current_fp_base_price
                else:
                    target_prices[h] = calculate_selling_price(
                        cost,
                        self._get_markup_for(mapping, h).to_rule(),
                        min_profit=self.config.pricing.min_profit,
                        round_step=self.config.pricing.round_step,
                        manual_multiplier=manual_multiplier,
                        funpay_fee_percent=self.config.pricing.funpay_fee_percent,
                    )
            else:
                prev = existing_lots.get(h)
                target_prices[h] = prev.last_price if prev else (
                    current_fp_base_price if h == BASE_DURATION else None
                )

        if (
            existing_group
            and existing_group["last_bot_base_price"] is not None
            and current_fp_base_price is not None
            and abs(current_fp_base_price - float(existing_group["last_bot_base_price"])) >= 0.5
        ):
            target_prices[BASE_DURATION] = current_fp_base_price

        base_should_active = (not balance_locked) and duration_available.get(BASE_DURATION, False)
        prev_base_rec = existing_lots.get(BASE_DURATION)
        base_target_price = target_prices[BASE_DURATION]

        updated_base = await self.funpay.update_lot(
            lot_id=mapping.base_lot_id,
            price=base_target_price if base_should_active and base_target_price else None,
            amount=mapping.lot_amount if base_should_active else None,
            active=base_should_active,
        )
        if prev_base_rec is None or prev_base_rec.last_active != base_should_active:
            if base_should_active:
                stats["activated"] += 1
            else:
                stats["deactivated"] += 1

        self.storage.upsert_managed_lot(
            base_lot_id=mapping.base_lot_id,
            hours=BASE_DURATION,
            funpay_lot_id=mapping.base_lot_id,
            kosell_product_id=product_id,
            subcategory_id=updated_base.subcategory_id,
            rendered_title_ru=updated_base.title_ru,
            rendered_title_en=updated_base.title_en,
            last_price=float(updated_base.price) if updated_base.price is not None else base_target_price,
            last_active=updated_base.active,
            disabled_by_balance=balance_locked,
            disabled_by_stock=not duration_available.get(BASE_DURATION, False),
        )

        missing_any_derived = any(h not in existing_lots for h in derived_durations)
        subcat_lots = (
            await self._get_subcat_lots_cached(base_fields.subcategory_id, subcat_lots_cache)
            if missing_any_derived
            else []
        )
        known_ids = {rec.funpay_lot_id for rec in self.storage.get_all_managed_lots()}
        known_ids.add(mapping.base_lot_id)

        for h in derived_durations:
            should_active = (not balance_locked) and duration_available.get(h, False)
            price_h = target_prices.get(h)
            rec = existing_lots.get(h)
            if price_h is None and rec is None:
                continue

            effective_price = price_h if price_h is not None else (rec.last_price if rec else 10.0)
            title_ru = render_lot_text(
                base_fields.title_ru, h, game_name=game_name, price=effective_price, lang="ru", ensure_duration=True
            )
            title_en = render_lot_text(
                base_fields.title_en, h, game_name=game_name, price=effective_price, lang="en", ensure_duration=bool(base_fields.title_en)
            )
            desc_ru = render_lot_text(
                base_fields.description_ru, h, game_name=game_name, price=effective_price, lang="ru", ensure_duration=False
            )
            desc_en = render_lot_text(
                base_fields.description_en, h, game_name=game_name, price=effective_price, lang="en", ensure_duration=False
            )

            if rec is None and subcat_lots:
                target_norm = _norm(title_ru)
                for candidate in subcat_lots:
                    if candidate.id not in known_ids and _norm(candidate.description) == target_norm:
                        rec = ManagedLotRecord(
                            base_lot_id=mapping.base_lot_id,
                            hours=h,
                            funpay_lot_id=candidate.id,
                            kosell_product_id=product_id,
                            subcategory_id=base_fields.subcategory_id,
                            rendered_title_ru=title_ru,
                            rendered_title_en=title_en,
                            last_price=float(candidate.price),
                            last_active=True,
                            disabled_by_balance=False,
                            disabled_by_stock=False,
                            updated_at=time.time(),
                        )
                        known_ids.add(candidate.id)
                        break

            if rec is None:
                new_lot_id = await self.funpay.clone_and_create_lot(
                    base_fields=base_fields,
                    title_ru=title_ru,
                    title_en=title_en,
                    description_ru=desc_ru,
                    description_en=desc_en,
                    price=effective_price,
                    amount=mapping.lot_amount,
                    active=should_active,
                    known_lot_ids=known_ids,
                )
                known_ids.add(new_lot_id)
                stats["created"] += 1
                self.storage.upsert_managed_lot(
                    base_lot_id=mapping.base_lot_id,
                    hours=h,
                    funpay_lot_id=new_lot_id,
                    kosell_product_id=product_id,
                    subcategory_id=base_fields.subcategory_id,
                    rendered_title_ru=title_ru,
                    rendered_title_en=title_en,
                    last_price=effective_price,
                    last_active=should_active,
                    disabled_by_balance=balance_locked,
                    disabled_by_stock=not duration_available.get(h, False),
                )
            else:
                prev_active = rec.last_active
                updated = await self.funpay.update_lot(
                    lot_id=rec.funpay_lot_id,
                    title_ru=title_ru,
                    title_en=title_en if base_fields.title_en else None,
                    description_ru=desc_ru,
                    description_en=desc_en if base_fields.description_en else None,
                    price=effective_price,
                    amount=mapping.lot_amount if should_active else None,
                    active=should_active,
                    copy_extra_fields_from=base_fields,
                )
                stats["updated"] += 1
                if prev_active != updated.active:
                    if updated.active:
                        stats["activated"] += 1
                    else:
                        stats["deactivated"] += 1
                self.storage.upsert_managed_lot(
                    base_lot_id=mapping.base_lot_id,
                    hours=h,
                    funpay_lot_id=rec.funpay_lot_id,
                    kosell_product_id=product_id,
                    subcategory_id=updated.subcategory_id,
                    rendered_title_ru=title_ru,
                    rendered_title_en=title_en,
                    last_price=effective_price,
                    last_active=updated.active,
                    disabled_by_balance=balance_locked,
                    disabled_by_stock=not duration_available.get(h, False),
                )

        content_hash = _hash_base_lot(
            base_fields.title_ru,
            base_fields.title_en,
            base_fields.description_ru,
            base_fields.description_en,
            base_fields.raw_fields,
        )
        self.storage.upsert_lot_group(
            base_lot_id=mapping.base_lot_id,
            kosell_product_id=product_id,
            game_name=game_name,
            subcategory_id=base_fields.subcategory_id,
            base_title_ru=base_fields.title_ru,
            base_title_en=base_fields.title_en,
            base_desc_ru=base_fields.description_ru,
            base_desc_en=base_fields.description_en,
            base_content_hash=content_hash,
            last_bot_base_price=float(updated_base.price)
            if updated_base.price is not None
            else base_target_price,
            manual_price_multiplier=manual_multiplier,
        )

    # ---------- Order Matching & Automated Delivery ----------

    def _match_order_to_managed_lot(
        self, order_details: Order, shortcut_desc: str = ""
    ) -> tuple[ManagedLotRecord, str] | None:
        managed = self.storage.get_all_managed_lots()
        if not managed:
            return None

        order_titles = {_norm(order_details.title), _norm(shortcut_desc)} - {""}
        exact_matches: list[ManagedLotRecord] = []
        for rec in managed:
            rec_titles = {_norm(rec.rendered_title_ru), _norm(rec.rendered_title_en)} - {""}
            if order_titles & rec_titles:
                exact_matches.append(rec)

        if exact_matches:
            if order_details.subcategory_id:
                for rec in exact_matches:
                    if rec.subcategory_id == order_details.subcategory_id:
                        group = self.storage.get_lot_group(rec.base_lot_id)
                        return rec, (group["game_name"] if group else "")
            rec = exact_matches[0]
            group = self.storage.get_lot_group(rec.base_lot_id)
            return rec, (group["game_name"] if group else "")

        combined = _norm(f"{order_details.title} {shortcut_desc}")
        m = _DURATION_EXTRACT_RE.search(combined)
        extracted_hours = int(m.group(1)) if m else None

        best: tuple[int, ManagedLotRecord, str] | None = None
        for rec in managed:
            if extracted_hours is not None and rec.hours != extracted_hours:
                continue
            if order_details.subcategory_id and rec.subcategory_id and rec.subcategory_id != order_details.subcategory_id:
                continue
            title_ru = _norm(rec.rendered_title_ru)
            group = self.storage.get_lot_group(rec.base_lot_id)
            game_name = group["game_name"] if group else ""

            score = 0
            if title_ru and (title_ru in combined or combined in title_ru):
                score += 100 + len(title_ru)
            elif game_name and _norm(game_name) in combined:
                score += 50 + len(game_name)

            if score > 0 and (best is None or score > best[0]):
                best = (score, rec, game_name)

        if best is not None:
            return best[1], best[2]
        return None

    async def _resolve_order_target(
        self,
        order_details: Order,
        shortcut_desc: str = "",
        *,
        game_category: str = "",
        short_description: str = "",
    ) -> tuple[int, int, str, int] | None:
        """Resolve (kosell_product_id, duration_hours, game_name, funpay_lot_id) for ANY paid order.

        1) First checks managed lots synced by the bot using real short_description & shortcut_desc.
        2) Fallback: matches directly by order title + game category against live KOSell catalog!
        """
        effective_title = short_description or shortcut_desc or order_details.title
        effective_subcat = (
            f"{game_category} {order_details.subcategory_name or ''}".strip()
            if game_category
            else (order_details.subcategory_name or "")
        )

        # Build a lightweight Order view with real short description for managed-lot matcher
        if short_description and order_details.title != short_description:
            match_order = order_details.model_copy(update={"title": short_description})
        else:
            match_order = order_details

        matched = self._match_order_to_managed_lot(match_order, shortcut_desc or effective_title)
        if matched is not None:
            rec, game_name = matched
            return rec.kosell_product_id, rec.hours, game_name or effective_title, rec.funpay_lot_id

        # Layer 2: Direct title-based match against live KOSell catalog ("судя по названию").
        # Require explicit duration (e.g. '3 часа', '24ч', '2 дня') OR explicit rental keyword so
        # we never accidentally fulfill unrelated non-rental FunPay orders (configs, macros, etc.).
        duration_hours = extract_duration_hours_from_text(
            f"{effective_title} {shortcut_desc}"
        ) or extract_duration_hours_from_text(order_details.full_description or "")

        combined_text = f"{effective_title} {shortcut_desc} {order_details.full_description or ''}"
        has_rental_word = bool(re.search(r"(?:аренд|rental|rent\b)", combined_text, re.IGNORECASE))
        if duration_hours is None and not has_rental_word:
            return None

        try:
            products = await self._get_products_for_order_match()
        except Exception as exc:
            logger.error("Не удалось загрузить каталог KOSell для поиска игры по названию: %s", exc)
            return None

        product = match_order_text_to_kosell_product(
            f"{effective_title} {shortcut_desc}",
            products,
            subcategory_name=effective_subcat,
        )
        if product is None:
            return None

        hours = duration_hours if duration_hours is not None else max(1, product.min_hours)
        if order_details.amount > 1 and (hours * order_details.amount) <= product.max_hours:
            hours = hours * order_details.amount
        hours = max(product.min_hours, min(product.max_hours, hours))

        logger.info(
            "Заказ #%s сопоставлен ПО НАЗВАНИЮ с KOSell: '%s' (product_id=%d, %dч)",
            order_details.id,
            product.name,
            product.id,
            hours,
        )
        return product.id, hours, product.name, 0

    async def check_pending_paid_orders(self) -> int:
        """Scan active PAID sales on FunPay and fulfill any unhandled KOSell rental orders."""
        if not hasattr(self.funpay, "get_active_sales"):
            return 0
        fulfilled = 0
        try:
            sales = await self.funpay.get_active_sales()
        except Exception as exc:
            logger.warning("Не удалось проверить активные заказы FunPay: %s", exc)
            return 0

        for order in sales:
            if self._stop_event.is_set():
                break
            if order.status is not OrderStatus.PAID:
                continue
            if self.storage.has_order_event(order.id, "non_rental_checked"):
                continue
            existing = self.storage.get_order(order.id)
            if existing and existing.status in ("processing", "delivered", "extended", "refunded", "failed"):
                continue
            await self.fulfill_order_by_id(
                order.id,
                fallback_chat_id=order.chat_id,
                fallback_buyer_id=order.buyer_id,
                fallback_buyer_name=order.buyer_username or "",
                fallback_desc=order.description or "",
                fallback_subcat_name=order.subcategory_name or "",
            )
            after = self.storage.get_order(order.id)
            if after and after.status == "delivered":
                fulfilled += 1
        return fulfilled

    async def handle_new_order_event(self, event: NewOrderEvent) -> None:
        await self.fulfill_order_by_id(
            event.order.id,
            fallback_chat_id=event.order.chat_id,
            fallback_buyer_id=event.order.buyer_id,
            fallback_buyer_name=event.order.buyer_username or "",
            fallback_desc=event.order.description or "",
            fallback_subcat_name=event.order.subcategory_name or "",
        )

    async def _delete_single_managed_lot(self, rec: ManagedLotRecord) -> bool:
        """Delete one managed lot from FunPay and remove its managed_lots row so it re-creates when back in stock."""
        if self.config.freeze_lot_changes:
            return False
        removed_remote = False
        try:
            if hasattr(self.funpay, "delete_lot"):
                await self.funpay.delete_lot(
                    rec.funpay_lot_id,
                    subcategory_id=rec.subcategory_id if rec.subcategory_id > 0 else None,
                )
                removed_remote = True
            else:
                removed_remote = await self.funpay.set_lot_active(rec.funpay_lot_id, False)
                self.storage.upsert_managed_lot(
                    base_lot_id=rec.base_lot_id,
                    hours=rec.hours,
                    funpay_lot_id=rec.funpay_lot_id,
                    kosell_product_id=rec.kosell_product_id,
                    subcategory_id=rec.subcategory_id,
                    rendered_title_ru=rec.rendered_title_ru,
                    rendered_title_en=rec.rendered_title_en,
                    last_price=rec.last_price,
                    last_active=False,
                    disabled_by_balance=rec.disabled_by_balance,
                    disabled_by_stock=True,
                )
                return removed_remote
        except Exception as exc:
            err_s = str(exc).lower()
            if "not found" not in err_s and "не найден" not in err_s:
                logger.warning("Не удалось удалить лот #%s в КД: %s", rec.funpay_lot_id, exc)
                return False
            removed_remote = True

        self.storage.delete_managed_lot(rec.base_lot_id, rec.hours)
        if removed_remote:
            # A slot was just freed on FunPay -> allow creating/restoring lots again!
            self._lot_cap_reached_until = 0.0
        return removed_remote

    async def _delete_lots_for_product(self, kosell_product_id: int) -> int:
        """Immediately DELETE all managed FunPay lots for an out-of-stock (in cooldown) KOSell game."""
        if kosell_product_id <= 0 or self.config.freeze_lot_changes:
            return 0
        deleted = 0
        lots_map = self.storage.get_managed_lots_for_base(-kosell_product_id)
        for rec in list(lots_map.values()):
            if await self._delete_single_managed_lot(rec):
                deleted += 1
        if deleted:
            logger.info(
                "🗑️ Удалено %d лотов игры #%d (в КД на KOSell — вернутся автоматически при появлении аккаунтов).",
                deleted,
                kosell_product_id,
            )
        return deleted

    async def fulfill_order_by_id(
        self,
        order_id: str,
        *,
        fallback_chat_id: int | str | None = None,
        fallback_buyer_id: int | None = None,
        fallback_buyer_name: str = "",
        fallback_desc: str = "",
        fallback_subcat_name: str = "",
    ) -> None:
        """Buy the matching rental on KOSell (by lot or title) and personally send credentials to buyer."""
        lock = self._order_locks.setdefault(order_id, asyncio.Lock())
        async with lock:
            existing = self.storage.get_order(order_id)
            if existing and existing.status in ("processing", "delivered", "extended", "refunded", "failed"):
                return
            already_notified_buyer = existing is not None and existing.status in ("waiting_stock", "failed")

            game_category = ""
            short_desc = ""
            parsed_buyer = ""
            is_my_sale = True
            try:
                if hasattr(self.funpay, "get_order_enriched"):
                    enriched = await self.funpay.get_order_enriched(order_id)
                    details = enriched.order
                    game_category = enriched.game_category
                    short_desc = enriched.short_description
                    parsed_buyer = enriched.buyer_username
                    is_my_sale = enriched.is_my_sale
                else:
                    details = await self.funpay.get_order(order_id)
            except Exception as exc:
                logger.error("Не удалось получить детали заказа #%s: %s", order_id, exc)
                return

            if details.status is not OrderStatus.PAID:
                return
            if not is_my_sale:
                return
            if details.seller_id is not None and self.funpay.user_id and details.seller_id != self.funpay.user_id:
                return

            if not game_category and fallback_subcat_name and "," in fallback_subcat_name:
                game_category = fallback_subcat_name.split(",", 1)[0].strip()

            # Detect paid EXTENSION lot ("Продление <игра> 1 час") -> extend active rental on KOSell!
            combined_order_title = f"{short_desc} {fallback_desc} {details.title}".lower()
            if "продление" in combined_order_title or "extend" in combined_order_title:
                ext_chat_id = await self.funpay.resolve_buyer_chat_id(
                    chat_id=details.chat_id or fallback_chat_id,
                    buyer_id=details.buyer_id or fallback_buyer_id,
                )
                ext_buyer = parsed_buyer or details.buyer_username or fallback_buyer_name or "Покупатель"
                if ext_chat_id is not None:
                    active_rental = self.storage.get_latest_order_for_chat(
                        str(ext_chat_id), buyer_username=ext_buyer
                    )
                    if active_rental and active_rental.rental_uid:
                        await self._fulfill_extension_order(
                            order_id=order_id,
                            details=details,
                            active_order=active_rental,
                            chat_id=ext_chat_id,
                            buyer_name=ext_buyer,
                        )
                        return

            resolved = await self._resolve_order_target(
                details,
                fallback_desc,
                game_category=game_category,
                short_description=short_desc,
            )
            if resolved is None:
                # Non-rental lot purchased on our store -> send 1-time 'Заказ выполнен...' prompt & notify Telegram!
                other_chat_id = await self.funpay.resolve_buyer_chat_id(
                    chat_id=details.chat_id or fallback_chat_id,
                    buyer_id=details.buyer_id or fallback_buyer_id,
                )
                sent_ok = await self._send_order_completed_prompt_once(order_id, other_chat_id)
                if sent_ok:
                    self.storage.try_claim_order_event(order_id, "non_rental_checked")
                if self.storage.try_claim_order_event(order_id, "tg_non_rental_notified"):
                    other_buyer = parsed_buyer or details.buyer_username or fallback_buyer_name or "Покупатель"
                    item_label = (short_desc or fallback_desc or game_category or details.title).strip()
                    sym = self.balance_monitor.currency_symbol
                    await self._notify_seller(
                        f"🛒 Новый заказ #{order_id}!\n"
                        f"👤 Покупатель: {other_buyer}\n"
                        f"📦 Товар: {item_label}\n"
                        f"💵 Сумма: {float(details.price):.2f} {sym}",
                        None,
                    )
                return

            kosell_product_id, duration_hours, game_name, fp_lot_id = resolved
            chat_id = await self.funpay.resolve_buyer_chat_id(
                chat_id=details.chat_id or fallback_chat_id,
                buyer_id=details.buyer_id or fallback_buyer_id,
            )
            buyer_name = parsed_buyer or details.buyer_username or fallback_buyer_name or "Покупатель"
            sale_price = float(details.price)
            currency = self.config.balance.currency

            if chat_id is None:
                await self._notify_seller(
                    f"❌ Заказ #{order_id} ({game_name}): не удалось определить чат покупателя {buyer_name}!",
                    None,
                )
                return

            order_rec = RentalOrderRecord(
                funpay_order_id=order_id,
                funpay_chat_id=str(chat_id),
                buyer_username=buyer_name,
                funpay_lot_id=fp_lot_id,
                kosell_product_id=kosell_product_id,
                game_name=game_name or details.title,
                duration_hours=duration_hours,
                rental_uid="",
                rental_number="",
                steam_login="",
                cost_paid=0.0,
                sale_price=sale_price,
                currency=currency,
                status="processing",
                expires_at="",
                created_at=time.time(),
                subcategory_id=int(details.subcategory_id or 0),
            )
            self.storage.save_order(order_rec)
            hours_text = format_hours_ru(duration_hours)
            logger.info(
                "💳 Оплачен заказ #%s от %s: покупаю на KOSell «%s» (%s)...",
                order_id,
                buyer_name,
                order_rec.game_name,
                hours_text,
            )

            try:
                if (
                    not already_notified_buyer
                    and self.config.kosell_verify_before_issue
                    and self.config.messages.preparing_account
                ):
                    prep_msg = self.config.messages.preparing_account.format(
                        game=order_rec.game_name, hours=duration_hours, hours_text=hours_text
                    )
                    await self.funpay.send_message(chat_id, prep_msg)

                max_price = (
                    round(sale_price * self.config.pricing.max_cost_ratio, 2)
                    if sale_price > 0 and self.config.pricing.max_cost_ratio > 0
                    else None
                )
                rental = await self.kosell.rent_account(
                    product_id=kosell_product_id,
                    duration_hours=duration_hours,
                    currency=currency,
                    idempotency_key=f"fp-{order_id}",
                    max_price=max_price,
                    verify_before_issue=self.config.kosell_verify_before_issue,
                )

                if rental.delivery_state in ("queued", "checking"):
                    await self.kosell.wait_for_delivery_ready(rental.rental_uid)

                creds = await self.kosell.get_credentials(rental.rental_uid)
                cost_paid = (
                    rental.price_rub
                    if currency == "RUB" and rental.price_rub is not None
                    else rental.price_paid_usd
                )
                buyer_text = self.config.messages.account_issued.format(
                    game=rental.product_name or order_rec.game_name,
                    hours=duration_hours,
                    hours_text=hours_text,
                    expires_at=_format_expiry(rental.expires_at),
                    login=creds.steam_login,
                    password=creds.steam_password,
                    rental_number=rental.rental_number,
                )
                await self.funpay.send_message(chat_id, buyer_text)
                await self._send_order_completed_prompt_once(order_id, chat_id)

                order_rec.rental_uid = rental.rental_uid
                order_rec.rental_number = rental.rental_number
                order_rec.steam_login = creds.steam_login
                order_rec.cost_paid = round(float(cost_paid), 2)
                order_rec.expires_at = rental.expires_at
                order_rec.status = "delivered"
                self.storage.save_order(order_rec)

                sym = self.balance_monitor.currency_symbol
                profit = round(sale_price - order_rec.cost_paid, 2)
                logger.info(
                    "✅ Аккаунт выдан покупателю %s по заказу #%s (%s, %s, прибыль %+.2f %s)",
                    buyer_name,
                    order_id,
                    order_rec.game_name,
                    hours_text,
                    profit,
                    sym,
                )
                await self._notify_seller(
                    f"💸 Выдана аренда по заказу #{order_id}!\n"
                    f"👤 Покупатель: {buyer_name}\n"
                    f"🎮 Игра: {order_rec.game_name} ({hours_text})\n"
                    f"🧾 Аренда KOSell: {rental.rental_number}\n"
                    f"💵 Продажа FunPay: {sale_price:.2f} {sym}\n"
                    f"💳 Себестоимость KOSell: {order_rec.cost_paid:.2f} {sym}\n"
                    f"📈 Чистая прибыль: {profit:+.2f} {sym}",
                    None,
                )
                await self.balance_monitor.check_balance()
            except Exception as exc:
                err_low = str(exc).lower()
                is_no_stock = (
                    "no available accounts" in err_low
                    or "нет свободных" in err_low
                    or "out of stock" in err_low
                )
                logger.exception("Ошибка выдачи заказа #%s: %s", order_id, exc)

                if is_no_stock:
                    deleted_cnt = await self._delete_lots_for_product(kosell_product_id)
                    refunded_ok = False
                    if hasattr(self.funpay, "refund_order"):
                        try:
                            await self.funpay.refund_order(order_id)
                            refunded_ok = True
                        except Exception as ref_exc:
                            logger.error("Не удалось выполнить авто-возврат заказа #%s: %s", order_id, ref_exc)

                    order_rec.status = "refunded" if refunded_ok else "failed"
                    self.storage.save_order(order_rec)

                    try:
                        if refunded_ok:
                            lot_note = (
                                " и временно удалил лот с витрины — как только аккаунт освободится, лот снова появится"
                                if deleted_cnt > 0
                                else ""
                            )
                            buyer_msg = (
                                f"💸 К сожалению, все аккаунты «{order_rec.game_name}» сейчас в КД (разобраны в аренду). "
                                f"Я сразу автоматически вернул вам деньги за заказ #{order_id}{lot_note}!"
                            )
                        else:
                            buyer_msg = (
                                f"⚠️ Все свободные аккаунты «{order_rec.game_name}» сейчас заняты в аренде. "
                                f"Продавец уже уведомлён и сейчас оформит вам возврат средств!"
                            )
                        await self.funpay.send_message(chat_id, buyer_msg)
                    except Exception:
                        pass

                    await self._notify_seller(
                        f"💸 {'Выполнен авто-возврат' if refunded_ok else 'Требуется ручной возврат'} заказа #{order_id} "
                        f"({order_rec.game_name}, {hours_text}): нет свободных аккаунтов на KOSell "
                        f"(удалено лотов в КД: {deleted_cnt}).",
                        None,
                    )
                else:
                    order_rec.status = "failed"
                    self.storage.save_order(order_rec)
                    if not already_notified_buyer:
                        try:
                            fail_msg = self.config.messages.delivery_failed_buyer.format(
                                game=order_rec.game_name, hours=duration_hours, hours_text=hours_text
                            )
                            await self.funpay.send_message(chat_id, fail_msg)
                        except Exception:
                            pass
                        await self._notify_seller(
                            f"❌ Ошибка автовыдачи заказа #{order_id} ({order_rec.game_name}, {hours_text}): {exc}",
                            None,
                        )
                try:
                    await self.balance_monitor.check_balance()
                except Exception:
                    pass

    # ---------- Chat Commands (!код / !данные / !rockstar) & AI Auto-Reply ----------

    def _is_our_steam_rental_lot(self, lot_id: int | None, lot_title: str) -> bool:
        """Return True ONLY if the viewed FunPay lot is one of our Steam account rental lots."""
        if lot_id is not None and lot_id > 0:
            if self.storage.find_managed_lot_by_funpay_id(lot_id) is not None:
                return True
            extend_map = self.storage.get_kv("extend_lots", {})
            if isinstance(extend_map, dict) and lot_id in {int(v) for v in extend_map.values() if v}:
                return True
            if any(g.base_lot_id == lot_id for g in self.config.games if g.base_lot_id > 0):
                return True

        title = (lot_title or "").strip()
        if not title:
            return False
        if _NON_STEAM_RENTAL_EXCLUDE_RE.search(title):
            return False
        if not _STRICT_RENTAL_LOT_RE.search(title):
            return False
        return True

    async def _get_chat_rental_context_cached(self, chat_id: int | str) -> ChatRentalContext | None:
        if not hasattr(self.funpay, "get_chat_rental_context"):
            return None
        key = str(chat_id)
        now = time.monotonic()
        cached = self._chat_context_cache.get(key)
        if cached is not None and (now - cached[0]) < 30.0:
            return cached[1]
        try:
            ctx = await self.funpay.get_chat_rental_context(chat_id)
            self._chat_context_cache[key] = (now, ctx)
            return ctx
        except Exception as exc:
            logger.warning("Не удалось проверить контекст лота для чата %s: %s", key, exc)
            return None

    async def _should_auto_reply_in_chat(
        self,
        chat_id: int | str,
        buyer_username: str,
        latest_order: RentalOrderRecord | None,
    ) -> bool:
        """Allow AI/auto-replies ONLY when a buyer writes on a Steam rental lot (never when we message other sellers)."""
        chat_id_str = str(chat_id)
        now = time.monotonic()

        ctx = await self._get_chat_rental_context_cached(chat_id)
        if ctx is not None:
            # 1. If FunPay shows 'Покупатель смотрит <lot>', trust the exact lot being viewed right now!
            if ctx.buyer_viewing_lot_id is not None or ctx.buyer_viewing_title:
                if self._is_our_steam_rental_lot(ctx.buyer_viewing_lot_id, ctx.buyer_viewing_title):
                    self._verified_rental_chats[chat_id_str] = now
                    self._seller_outgoing_chats.discard(chat_id_str)
                    return True
                # Buyer is viewing a NON-rental lot (e.g. macro, BlueStacks, permanent account) -> stay silent!
                self._verified_rental_chats.pop(chat_id_str, None)
                return False

            # 2. No 'Покупатель смотрит' banner: if we initiated this chat to another seller, NEVER reply!
            if (ctx.initiated_by_self or chat_id_str in self._seller_outgoing_chats) and latest_order is None:
                return False
        else:
            if chat_id_str in self._seller_outgoing_chats and latest_order is None:
                return False

        # 3. Buyer already purchased a Steam rental from us (active or expired within the last 6 hours)
        if latest_order is not None and latest_order.rental_uid:
            exp_dt = _parse_iso_utc(latest_order.expires_at)
            if exp_dt is None:
                return True
            remaining_sec = (exp_dt - datetime.now(timezone.utc)).total_seconds()
            if remaining_sec >= -21600:  # active or finished within last 6 hours
                return True

        # 4. Buyer opened chat from one of our Steam rental lots within the last 20 minutes
        verified_at = self._verified_rental_chats.get(chat_id_str)
        if verified_at is not None and (now - verified_at) < 1200.0:
            return True

        return False

    async def _send_order_completed_prompt_once(
        self, order_id: str, chat_id: int | str | None
    ) -> bool:
        """Send 1-time 'Заказ выполнен...' confirmation prompt to buyer for ANY purchased lot."""
        if chat_id is None:
            return False
        async with self._prompt_lock:
            if self.storage.has_order_event(order_id, "order_completed_prompt"):
                return True
            try:
                await self.funpay.send_message(chat_id, ORDER_COMPLETED_PROMPT_TEXT)
                self.storage.try_claim_order_event(order_id, "order_completed_prompt")
                logger.info("📩 Отправлена просьба подтвердить заказ #%s (1 раз)", order_id)
                return True
            except Exception as exc:
                logger.warning("Не удалось отправить просьбу подтвердить заказ #%s: %s", order_id, exc)
                return False

    def _is_self_as_buyer_system_msg(self, text: str) -> bool:
        uname = (getattr(self.funpay, "username", "") or "").strip().lower()
        if not uname:
            return False
        low = " ".join((text or "").lower().split())
        return f"покупатель {uname} " in f"{low} " or f"buyer {uname} " in f"{low} "

    async def _handle_order_confirmed_event(self, msg: Message) -> None:
        """When buyer confirms ANY order on our store -> ask for a review once."""
        order_id = (msg.order_id or "").lstrip("#").strip()
        if not order_id or self._is_self_as_buyer_system_msg(msg.text or ""):
            return
        if hasattr(self.funpay, "get_order_enriched"):
            try:
                enr = await self.funpay.get_order_enriched(order_id)
                if not enr.is_my_sale:
                    return
            except Exception:
                pass
        if not self.storage.try_claim_order_event(order_id, "order_confirmed_review_ask"):
            return
        try:
            await self.funpay.send_message(msg.chat_id, ORDER_CONFIRMED_REVIEW_ASK_TEXT)
            logger.info("💬 Покупатель подтвердил заказ #%s — отправлена просьба об отзыве", order_id)
        except Exception as exc:
            logger.error("Не удалось отправить просьбу об отзыве для #%s: %s", order_id, exc)

    async def _handle_feedback_event(self, msg: Message) -> None:
        """When buyer leaves/edits a review on ANY order -> reply '<Название товара>\\nСпасибо за покупку!'."""
        if not hasattr(self.funpay, "reply_review"):
            return
        order_id = (msg.order_id or "").lstrip("#").strip()
        if not order_id or self._is_self_as_buyer_system_msg(msg.text or ""):
            return

        event_key = (
            "review_replied"
            if msg.type is MessageType.NEW_FEEDBACK
            else f"review_replied_edit_{msg.id}"
        )
        product_title = ""
        if hasattr(self.funpay, "get_order_enriched"):
            try:
                enr = await self.funpay.get_order_enriched(order_id)
                if not enr.is_my_sale:
                    return
                product_title = (
                    enr.short_description
                    or enr.game_category
                    or (enr.order.subcategory_name or "")
                ).strip()
                if not product_title and enr.order.title and not enr.order.title.lower().startswith("заказ"):
                    product_title = enr.order.title.strip()
            except Exception as exc:
                logger.warning("Не удалось получить название товара для отзыва #%s: %s", order_id, exc)
        elif hasattr(self.funpay, "get_order"):
            try:
                ord_obj = await self.funpay.get_order(order_id)
                if ord_obj.seller_id is not None and self.funpay.user_id and ord_obj.seller_id != self.funpay.user_id:
                    return
                if ord_obj.title and not ord_obj.title.lower().startswith("заказ"):
                    product_title = ord_obj.title.strip()
                elif ord_obj.subcategory_name:
                    product_title = ord_obj.subcategory_name.strip()
            except Exception:
                pass

        if not product_title:
            rec = self.storage.get_order(order_id)
            if rec and rec.game_name:
                product_title = rec.game_name.strip()
            else:
                product_title = "Товар"

        if not self.storage.try_claim_order_event(order_id, event_key):
            return

        reply_text = f"{product_title}\nСпасибо за покупку!"
        try:
            await self.funpay.reply_review(order_id, reply_text)
        except Exception as exc:
            logger.error("Не удалось ответить на отзыв к заказу #%s: %s", order_id, exc)

        # Send the promised gift link in the buyer's chat (at most once per order)
        if msg.chat_id and self.storage.try_claim_order_event(order_id, "review_gift_sent"):
            try:
                await self.funpay.send_message(msg.chat_id, ORDER_REVIEW_GIFT_TEXT)
                logger.info("🎁 Отправлен подарок за отзыв в чат покупателя (заказ #%s)", order_id)
            except Exception as exc:
                logger.error("Не удалось отправить подарок за отзыв #%s: %s", order_id, exc)

    async def handle_new_message_event(self, event: NewMessageEvent) -> None:
        msg: Message = event.message
        if msg.is_system:
            if msg.type is MessageType.ORDER_PURCHASED and msg.order_id:
                await self.fulfill_order_by_id(
                    msg.order_id,
                    fallback_chat_id=msg.chat_id,
                    fallback_desc=msg.text or "",
                )
            elif msg.type in (MessageType.ORDER_CONFIRMED, MessageType.ORDER_CONFIRMED_BY_ADMIN) and msg.order_id:
                await self._handle_order_confirmed_event(msg)
            elif msg.type in (MessageType.NEW_FEEDBACK, MessageType.FEEDBACK_CHANGED) and msg.order_id:
                await self._handle_feedback_event(msg)
            return

        chat_id_str = str(msg.chat_id)
        text = (msg.text or "").strip()

        if msg.author_id is not None and self.funpay.user_id and msg.author_id == self.funpay.user_id:
            # Track manual outgoing chats initiated by the account owner (e.g. writing to other sellers)
            sent_by_bot = (
                hasattr(self.funpay, "was_sent_by_bot")
                and self.funpay.was_sent_by_bot(msg.chat_id, text)
            )
            if not sent_by_bot and chat_id_str not in self._verified_rental_chats:
                if self.storage.get_latest_order_for_chat(chat_id_str) is None:
                    self._seller_outgoing_chats.add(chat_id_str)
            return

        if not text:
            return

        buyer_name = msg.author or chat_id_str
        latest = self.storage.get_latest_order_for_chat(chat_id_str, buyer_username=buyer_name)

        if _GUARD_CMD_RE.match(text):
            if latest and latest.rental_uid:
                await self._send_steam_guard_code(msg.chat_id, latest)
                return

        if _CREDS_CMD_RE.match(text):
            if latest and latest.rental_uid:
                await self._resend_credentials(msg.chat_id, latest)
                return

        if _ROCKSTAR_CMD_RE.match(text):
            if latest and latest.rental_uid:
                await self._send_rockstar_code(msg.chat_id, latest)
                return

        # Buyer replies "+" (after 15-min warning) or writes "продлить" / "!продлить"
        if _EXTEND_PLUS_RE.match(text) or _EXTEND_EXPLICIT_RE.match(text):
            if latest and latest.rental_uid:
                if _EXTEND_EXPLICIT_RE.match(text) or latest.awaiting_extend:
                    await self._handle_extend_request(msg.chat_id, latest)
                    return

        if self.ai_responder.is_ready:
            if not await self._should_auto_reply_in_chat(msg.chat_id, buyer_name, latest):
                logger.debug(
                    "Пропуск автоответа в чате %s (%s): чат не относится к лоту аренды Steam.",
                    chat_id_str,
                    buyer_name,
                )
                return
            reply = await self.ai_responder.generate_reply(
                chat_id=chat_id_str,
                buyer_username=buyer_name,
                user_message=text,
            )
            if reply:
                try:
                    await self.funpay.send_message(msg.chat_id, reply)
                except Exception as exc:
                    logger.error("Не удалось отправить ответ ИИ в чат %s: %s", chat_id_str, exc)

    # ---------- Rental Expiry Warnings (15m), Extension Lots (qty=9999) & Confirm Ask ----------

    async def _quote_extend_1h_selling_price(self, order: RentalOrderRecord) -> float:
        """Calculate selling price for 1 hour of extension (KOSell extend price + seller markup)."""
        currency = self.config.balance.currency
        cost_1h: float | None = None
        try:
            q = await self.kosell.calculate_extend_price(order.rental_uid, 1)
            cost_1h = q.for_currency(currency)
        except Exception:
            try:
                q2 = await self.kosell.calculate_price(order.kosell_product_id, 1)
                cost_1h = q2.for_currency(currency)
            except Exception:
                cost_1h = max(1.0, order.cost_paid / max(1, order.duration_hours))

        markup_cfg = self.config.pricing.markups.get("1") or self.config.pricing.markups["3"]
        return calculate_selling_price(
            cost_1h,
            markup_cfg.to_rule(),
            min_profit=self.config.pricing.min_profit,
            round_step=self.config.pricing.round_step,
            funpay_fee_percent=self.config.pricing.funpay_fee_percent,
        )

    async def check_rental_expirations(self) -> dict[str, int]:
        """Notify buyers 15 min before expiry (offering '+' extension) and ask to confirm after expiry."""
        stats = {"warned": 0, "finished": 0}
        now_utc = datetime.now(timezone.utc)
        rentals = self.storage.get_unnotified_delivered_rentals()

        for order in rentals:
            if self._stop_event.is_set():
                break
            exp_dt = _parse_iso_utc(order.expires_at)
            if exp_dt is None:
                continue

            remaining_sec = (exp_dt - now_utc).total_seconds()
            chat_id: int | str = int(order.funpay_chat_id) if order.funpay_chat_id.isdigit() else order.funpay_chat_id

            # 1. 15 minutes (<= 900s) remaining -> warn buyer and offer "+" to create extension lot!
            if 0 < remaining_sec <= 900 and not order.warned_15m:
                try:
                    price_1h = await self._quote_extend_1h_selling_price(order)
                    sym = self.balance_monitor.currency_symbol
                    exp_msk = _format_expiry(order.expires_at)
                    msg = (
                        f"⏰ До окончания вашей аренды «{order.game_name}» осталось менее 15 минут "
                        f"(до {exp_msk})!\n\n"
                        f"Хотите продлить аренду?\n"
                        f"👉 Напишите в этот чат: +\n"
                        f"Я сразу создам для вас лот «Продление {order.game_name} 1 час» "
                        f"({format_price(price_1h)} {sym}/ч, количество до 9999 на ваш выбор)!"
                    )
                    await self.funpay.send_message(chat_id, msg)
                    order.warned_15m = True
                    order.awaiting_extend = True
                    self.storage.save_order(order)
                    stats["warned"] += 1
                    logger.info(
                        "⏰ Отправлено напоминание за 15 мин покупателю %s (%s, заказ #%s)",
                        order.buyer_username,
                        order.game_name,
                        order.funpay_order_id,
                    )
                except Exception as exc:
                    logger.error("Ошибка отправки 15-мин уведомления для #%s: %s", order.funpay_order_id, exc)

            # 2. Rental expired -> ask buyer to confirm purchase & leave a review!
            elif remaining_sec <= 0 and not order.finished_notified:
                try:
                    # Only send message if expired within the last 12 hours (don't spam ancient rentals)
                    if remaining_sec >= -43200:
                        msg = (
                            f"⌛ Время вашей аренды «{order.game_name}» подошло к концу!\n"
                            f"🙏 Пожалуйста, подтвердите выполнение заказа #{order.funpay_order_id} на FunPay "
                            f"и оставьте отзыв — это очень помогает магазину FR3AKK!\n"
                            f"Если захотите поиграть ещё — всегда рады видеть вас снова 🔥"
                        )
                        await self.funpay.send_message(chat_id, msg)
                    order.finished_notified = True
                    order.awaiting_extend = False
                    self.storage.save_order(order)
                    stats["finished"] += 1
                    logger.info(
                        "⌛ Завершена аренда #%s (%s) — отправлена просьба подтвердить заказ покупателю %s",
                        order.funpay_order_id,
                        order.game_name,
                        order.buyer_username,
                    )
                except Exception as exc:
                    logger.error("Ошибка отправки завершения аренды #%s: %s", order.funpay_order_id, exc)

        return stats

    async def _resolve_subcategory_for_order(self, order: RentalOrderRecord) -> int | None:
        if order.subcategory_id > 0:
            return order.subcategory_id
        lots = self.storage.get_managed_lots_for_base(-order.kosell_product_id)
        for rec in lots.values():
            if rec.subcategory_id > 0:
                return rec.subcategory_id
        cat_index = await self._load_funpay_category_index()
        if cat_index is not None:
            m = cat_index.match_game(order.game_name, self.config.template.preferred_subcategory)
            if m is not None:
                return m.subcategory.id
        return self.config.template.subcategory_id

    async def _handle_extend_request(self, chat_id: int | str, order: RentalOrderRecord) -> None:
        """Create or reuse 'Продление <игра> 1 час' (amount=9999) when buyer sends '+'."""
        exp_dt = _parse_iso_utc(order.expires_at)
        if exp_dt is not None and exp_dt <= datetime.now(timezone.utc):
            order.awaiting_extend = False
            self.storage.save_order(order)
            await self.funpay.send_message(
                chat_id,
                f"⌛ Время аренды «{order.game_name}» уже истекло — продлить её нельзя. "
                f"Вы можете оформить новую аренду в магазине FR3AKK!",
            )
            return

        price_1h = await self._quote_extend_1h_selling_price(order)
        sym = self.balance_monitor.currency_symbol
        subcat_id = await self._resolve_subcategory_for_order(order)
        if not subcat_id:
            await self.funpay.send_message(
                chat_id,
                "⚠️ Не удалось определить категорию для лота продления — продавец уже уведомлён!",
            )
            await self._notify_seller(
                f"⚠️ Покупатель {order.buyer_username} хочет продлить «{order.game_name}», "
                f"но не определена подкатегория FunPay.",
                None,
            )
            return

        title_ru = f"Продление {order.game_name} 1 час | FR3AKK"
        title_en = f"Extension {order.game_name} 1 hour | FR3AKK"
        desc_ru = (
            f"⏱ Продление активной аренды «{order.game_name}» на 1 час (магазин FR3AKK).\n"
            f"🔢 Выберите нужное количество штук = количество часов продления (например: 3 шт. = +3 часа).\n"
            f"⚡ Сразу после оплаты время вашей текущей аренды автоматически увеличится!"
        )
        desc_en = (
            f"⏱ Extend your active rental for {order.game_name} by 1 hour (FR3AKK).\n"
            f"🔢 Quantity = number of hours to add. Automatic extension right after payment!"
        )

        extend_lots_map: dict[str, int] = dict(self.storage.get_kv("extend_lots", {}))
        existing_ext_id = extend_lots_map.get(str(order.kosell_product_id)) or order.extend_lot_id

        # Also check seller's live lots in subcategory for an existing extension lot to avoid duplicates
        if not existing_ext_id:
            try:
                my_lots = await self.funpay.get_my_lots(subcat_id)
                for cand in my_lots:
                    low = (cand.description or "").lower()
                    if "продление" in low and _norm(order.game_name) in _norm(low):
                        existing_ext_id = cand.id
                        break
            except Exception:
                pass

        extend_lot_id: int | None = None
        if self.config.freeze_lot_changes:
            if existing_ext_id:
                extend_lot_id = int(existing_ext_id)
            else:
                await self.funpay.send_message(
                    chat_id,
                    "⚠️ Автосоздание новых лотов продления временно приостановлено. Продавец уже уведомлён и поможет продлить аренду!",
                )
                await self._notify_seller(
                    f"⏱ Покупатель {order.buyer_username} хочет продлить «{order.game_name}» (создание лотов заморожено).",
                    None,
                )
                return
        elif existing_ext_id:
            try:
                await self.funpay.update_lot(
                    lot_id=int(existing_ext_id),
                    title_ru=title_ru,
                    title_en=title_en,
                    description_ru=desc_ru,
                    description_en=desc_en,
                    price=price_1h,
                    amount=9999,
                    active=True,
                )
                extend_lot_id = int(existing_ext_id)
            except Exception as exc:
                logger.warning("Не удалось обновить старый лот продления #%s: %s", existing_ext_id, exc)
                existing_ext_id = 0

        if not extend_lot_id:
            try:
                if hasattr(self.funpay, "get_smart_new_lot_fields"):
                    base_fields = await self.funpay.get_smart_new_lot_fields(subcat_id)
                else:
                    base_fields = await self.funpay.get_new_lot_fields(subcat_id)

                known_ids = {rec.funpay_lot_id for rec in self.storage.get_all_managed_lots()}
                extend_lot_id = await self.funpay.clone_and_create_lot(
                    base_fields=base_fields,
                    title_ru=title_ru,
                    title_en=title_en,
                    description_ru=desc_ru,
                    description_en=desc_en,
                    price=price_1h,
                    amount=9999,
                    active=True,
                    known_lot_ids=known_ids,
                )
            except Exception as exc:
                logger.error("Не удалось создать лот продления для '%s': %s", order.game_name, exc)
                await self.funpay.send_message(
                    chat_id,
                    "⚠️ Не удалось автоматически создать лот продления (возможно, на аккаунте достигнут лимит 500 лотов FunPay). "
                    "Продавец уже уведомлён и скоро пришлёт вам ссылку!",
                )
                await self._notify_seller(
                    f"⚠️ Покупатель {order.buyer_username} нажал '+' для продления «{order.game_name}», "
                    f"но не удалось создать лот продления ({exc}). Освободите 1 слот лота (<500) на FunPay!",
                    None,
                )
                return

        extend_lots_map[str(order.kosell_product_id)] = extend_lot_id
        self.storage.set_kv("extend_lots", extend_lots_map)
        order.extend_lot_id = extend_lot_id
        order.awaiting_extend = False
        self.storage.save_order(order)

        lot_url = f"https://funpay.com/lots/offer?id={extend_lot_id}"
        await self.funpay.send_message(
            chat_id,
            f"✅ Создал для вас лот продления «{order.game_name}»!\n"
            f"🔗 Ссылка: {lot_url}\n"
            f"💰 Цена: {format_price(price_1h)} {sym} за 1 час (в поле «Количество» укажите нужное число часов, доступно до 9999).\n"
            f"⚡ Сразу после оплаты ваша текущая аренда автоматически продлится!",
        )
        logger.info(
            "➕ Создан/обновлён лот продления #%s (qty=9999, %s %s/ч) для %s (%s)",
            extend_lot_id,
            format_price(price_1h),
            sym,
            order.buyer_username,
            order.game_name,
        )

    async def _fulfill_extension_order(
        self,
        *,
        order_id: str,
        details: Order,
        active_order: RentalOrderRecord,
        chat_id: int | str,
        buyer_name: str,
    ) -> None:
        """Process a paid FunPay extension order by calling KOSell /rental/{uid}/extend-once."""
        hours_to_add = max(1, int(details.amount or 1))
        sale_price = float(details.price)
        currency = self.config.balance.currency

        ext_rec = RentalOrderRecord(
            funpay_order_id=order_id,
            funpay_chat_id=str(chat_id),
            buyer_username=buyer_name,
            funpay_lot_id=active_order.extend_lot_id,
            kosell_product_id=active_order.kosell_product_id,
            game_name=f"Продление: {active_order.game_name}",
            duration_hours=hours_to_add,
            rental_uid=active_order.rental_uid,
            rental_number=active_order.rental_number,
            steam_login=active_order.steam_login,
            cost_paid=0.0,
            sale_price=sale_price,
            currency=currency,
            status="processing",
            expires_at=active_order.expires_at,
            created_at=time.time(),
            subcategory_id=int(details.subcategory_id or active_order.subcategory_id),
            warned_15m=True,
            finished_notified=True,  # notifications stay tracked on the primary rental record
        )
        self.storage.save_order(ext_rec)

        try:
            max_price = (
                round(sale_price * self.config.pricing.max_cost_ratio, 2)
                if sale_price > 0 and self.config.pricing.max_cost_ratio > 0
                else None
            )
            res = await self.kosell.extend_rental(
                rental_uid=active_order.rental_uid,
                hours=hours_to_add,
                currency=currency,
                idempotency_key=f"fp-ext-{order_id}",
                max_price=max_price,
            )

            # Update primary rental expiration & reset 15-min warning for the new end time!
            active_order.expires_at = res.new_expires_at or active_order.expires_at
            active_order.duration_hours += res.hours_added
            active_order.warned_15m = False
            active_order.awaiting_extend = False
            active_order.finished_notified = False
            self.storage.save_order(active_order)

            ext_rec.cost_paid = round(float(res.price_paid), 2)
            ext_rec.expires_at = active_order.expires_at
            ext_rec.status = "extended"
            self.storage.save_order(ext_rec)

            added_text = format_hours_ru(res.hours_added)
            new_exp_msk = _format_expiry(active_order.expires_at)
            await self.funpay.send_message(
                chat_id,
                f"✅ Ваша аренда «{active_order.game_name}» успешно продлена на {added_text}!\n"
                f"⏳ Новое время окончания: {new_exp_msk}\n"
                f"📲 Код Steam Guard по-прежнему доступен по команде !код.",
            )
            await self._send_order_completed_prompt_once(order_id, chat_id)

            sym = self.balance_monitor.currency_symbol
            profit = round(sale_price - ext_rec.cost_paid, 2)
            logger.info(
                "✅ Продлена аренда #%s (%s) на +%dч для %s (прибыль %+.2f %s)",
                order_id,
                active_order.game_name,
                res.hours_added,
                buyer_name,
                profit,
                sym,
            )
            await self._notify_seller(
                f"⏱ Продлена аренда по заказу #{order_id}!\n"
                f"👤 Покупатель: {buyer_name}\n"
                f"🎮 Игра: {active_order.game_name} (+{added_text})\n"
                f"⏳ До: {new_exp_msk}\n"
                f"💵 Продажа: {sale_price:.2f} {sym} | Себестоимость: {ext_rec.cost_paid:.2f} {sym} | Прибыль: {profit:+.2f} {sym}",
                None,
            )
            await self.balance_monitor.check_balance()
        except Exception as exc:
            logger.exception("Ошибка продления заказа #%s: %s", order_id, exc)
            ext_rec.status = "failed"
            self.storage.save_order(ext_rec)
            await self.funpay.send_message(
                chat_id,
                f"⚠️ Возникла ошибка при автоматическом продлении «{active_order.game_name}». "
                f"Продавец уже уведомлён и скоро продлит аренду вручную!",
            )
            await self._notify_seller(
                f"❌ Ошибка продления заказа #{order_id} ({active_order.game_name}, +{hours_to_add}ч): {exc}",
                None,
            )

    async def _send_steam_guard_code(
        self,
        chat_id: int | str,
        order: RentalOrderRecord,
        *,
        max_attempts: int = 3,
        retry_delay: float = 4.0,
    ) -> None:
        """Fetch live Steam Guard code directly from KOSell with automatic retry."""
        exp_dt = _parse_iso_utc(order.expires_at)
        if exp_dt is not None and exp_dt <= datetime.now(timezone.utc):
            await self.funpay.send_message(
                chat_id,
                f"⌛ Срок вашей аренды «{order.game_name}» (до {_format_expiry(order.expires_at)}) уже истёк, "
                f"поэтому код Steam Guard больше недоступен. Чтобы поиграть ещё — оформите новую аренду!",
            )
            return

        last_error = ""
        for attempt in range(1, max_attempts + 1):
            try:
                code_info = await self.kosell.get_steam_code(order.rental_uid)
                if code_info.success and code_info.code:
                    exp = f" (действует ~{code_info.expires_in} сек)" if code_info.expires_in else ""
                    reply = f"🔐 Ваш код Steam Guard ({order.game_name}): {code_info.code}{exp}"
                    logger.info(
                        "🔐 Выдан код Steam Guard покупателю %s (%s): %s",
                        order.buyer_username or chat_id,
                        order.game_name,
                        code_info.code,
                    )
                    await self.funpay.send_message(chat_id, reply)
                    return
                last_error = code_info.error or "код ещё не сгенерирован"
                if "not active" in last_error.lower() or "expired" in last_error.lower():
                    await self.funpay.send_message(
                        chat_id,
                        f"⌛ Аренда «{order.game_name}» уже завершена (до {_format_expiry(order.expires_at)}), "
                        f"поэтому код Steam Guard больше не выдаётся.",
                    )
                    return
            except KOSellAPIError as exc:
                last_error = exc.message
                if "not active" in last_error.lower() or "expired" in last_error.lower():
                    await self.funpay.send_message(
                        chat_id,
                        f"⌛ Аренда «{order.game_name}» уже завершена (до {_format_expiry(order.expires_at)}), "
                        f"поэтому код Steam Guard больше не выдаётся.",
                    )
                    return
                if exc.status_code in (400, 404, 410):
                    break
            except Exception as exc:
                logger.error("Ошибка получения Steam Guard для %s: %s", order.rental_uid, exc)
                last_error = str(exc)

            if attempt < max_attempts:
                await asyncio.sleep(retry_delay)

        reply = (
            f"⏳ Не удалось сразу получить код Steam Guard ({last_error}). "
            f"Если вы только нажали вход в Steam, подождите 5 секунд и напишите !код ещё раз."
        )
        await self.funpay.send_message(chat_id, reply)

    async def _resend_credentials(self, chat_id: int | str, order: RentalOrderRecord) -> None:
        try:
            creds = await self.kosell.get_credentials(order.rental_uid)
            reply = (
                f"🔑 Ваши данные от аренды ({order.game_name}):\n"
                f"Логин Steam: {creds.steam_login}\n"
                f"Пароль Steam: {creds.steam_password}\n"
                f"📲 Для кода Steam Guard напишите: !код"
            )
        except Exception as exc:
            reply = f"⚠️ Не удалось получить данные аренды ({exc}). Возможно, срок аренды уже истёк."
        await self.funpay.send_message(chat_id, reply)

    async def _send_rockstar_code(self, chat_id: int | str, order: RentalOrderRecord) -> None:
        try:
            data = await self.kosell.get_rockstar_code(order.rental_uid)
            code = data.get("code") if isinstance(data, dict) else None
            reply = (
                f"🔐 Ваш код Rockstar ({order.game_name}): {code}"
                if code
                else f"⏳ Код Rockstar пока не найден ({data}). Попробуйте ещё раз через 10 секунд."
            )
        except Exception as exc:
            reply = f"⚠️ Не удалось получить код Rockstar: {exc}"
        await self.funpay.send_message(chat_id, reply)
