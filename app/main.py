"""Main entrypoint, 24/7 runtime orchestrator, and interactive Windows CLI menu."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from colorama import Fore, Style, init as colorama_init
from funpay import NewMessageEvent, NewOrderEvent

from app import __version__
from app.ai_responder import AIResponder
from app.balance_monitor import BalanceMonitor
from app.config import (
    BotConfig,
    GameLotMapping,
    MarkupItemConfig,
    load_config,
    save_config,
)
from app.funpay_service import FunPayService
from app.kosell_client import KOSellClient
from app.pricing import FIXED_DURATIONS, format_hours_ru
from app.rental_manager import RentalManager
from app.state_sync import CloudStateSync
from app.storage import BotStorage
from app.telegram_bot import TelegramController
from app.web_server import StatusWebServer

logger = logging.getLogger("KosellBot")


def _configure_logging(level_name: str, data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    log_file = data_dir / "bot.log"
    level = getattr(logging, level_name.upper(), logging.INFO)

    handlers: list[logging.Handler] = [
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(log_file, encoding="utf-8"),
    ]
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
        force=True,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def _format_uptime(seconds: float) -> str:
    sec = max(0, int(seconds))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    parts: list[str] = []
    if days:
        parts.append(f"{days}д")
    if hours:
        parts.append(f"{hours}ч")
    parts.append(f"{mins}м")
    return " ".join(parts)


class KosellRentalBotApp:
    """Runs FunPay event listener, KOSell sync loop, balance monitor, Telegram & web server."""

    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self.started_at = time.time()
        self._stop_event = asyncio.Event()

        data_dir = Path(config.data_dir)
        data_dir.mkdir(parents=True, exist_ok=True)
        db_path = data_dir / "bot_state.db"
        self.state_sync = CloudStateSync(db_path)
        self.state_sync.restore_if_needed()
        self.storage = BotStorage(db_path)

        self.kosell = KOSellClient(
            api_key=config.kosell_api_key,
            base_url=config.kosell_base_url,
        )
        self.funpay = FunPayService(
            golden_key=config.funpay_golden_key,
            currency=config.balance.currency,
            proxy=config.funpay_proxy,
            user_agent=config.funpay_user_agent,
        )

        self.telegram = TelegramController(
            config.telegram,
            on_status=self._tg_status,
            on_balance=self._tg_balance,
            on_sync=self._tg_sync,
            on_confirm_enable=self._tg_confirm_enable,
            on_disable_all=self._tg_disable_all,
            on_orders=self._tg_orders,
            on_toggle_ai=self._tg_toggle_ai,
            storage=self.storage,
            on_admin_bound=lambda: self.state_sync.backup_once(force=True),  # type: ignore[arg-type]
        )

        self.ai_responder = AIResponder(
            config.ai_responder,
            self.storage,
            catalog_context_provider=self._get_catalog_for_ai,
            on_call_seller=lambda text: self.notify_seller(text, None),
        )

        self.balance_monitor = BalanceMonitor(
            config.balance,
            self.kosell,
            self.storage,
            notify=self.notify_seller,
            disable_all_lots=self._disable_all_lots_cb,
            enable_lots=self._enable_lots_cb,
        )

        self.rental_manager = RentalManager(
            config,
            self.kosell,
            self.funpay,
            self.storage,
            self.balance_monitor,
            self.ai_responder,
            notify_seller=self.notify_seller,
            stop_event=self._stop_event,
        )
        self._bg_tasks: list[asyncio.Task] = []

        self.web_server = StatusWebServer(
            config.web.host,
            config.web.port,
            self._get_status_snapshot,
        )

    def _get_catalog_for_ai(self) -> str:
        return self.rental_manager.build_catalog_context_for_ai()

    async def notify_seller(self, text: str, action: str | None = None) -> None:
        logger.info("[УВЕДОМЛЕНИЕ ПРОДАВЦУ] %s", text.replace("\n", " | "))
        await self.telegram.notify_admins(text, action=action)

    async def _disable_all_lots_cb(self) -> int:
        return await self.rental_manager.disable_all_managed_lots(reason_balance=True)

    async def _enable_lots_cb(self) -> int:
        return await self.rental_manager.enable_eligible_lots()

    def _get_status_snapshot(self) -> dict[str, Any]:
        stats = self.storage.get_stats()
        bal = self.balance_monitor.get_status()
        return {
            "version": __version__,
            "uptime_seconds": int(time.time() - self.started_at),
            "uptime_human": _format_uptime(time.time() - self.started_at),
            "funpay_username": self.funpay.username or "подключение...",
            "kosell_balance": bal.balance,
            "currency": bal.currency,
            "currency_symbol": self.balance_monitor.currency_symbol,
            "balance_locked": bal.locked,
            "waiting_confirmation": bal.waiting_confirmation,
            "ai_enabled": self.ai_responder.is_ready,
            "last_sync_summary": self.rental_manager.last_sync_summary,
            **stats,
        }

    # ---------- Telegram Command Handlers ----------

    async def _tg_status(self) -> str:
        s = self._get_status_snapshot()
        bal = f"{s['kosell_balance']:.2f} {s['currency_symbol']}" if s["kosell_balance"] is not None else "—"
        lock_line = ""
        if s["balance_locked"]:
            lock_line = "\n🛑 СТАТУС: Лоты отключены из-за низкого баланса!"
            if s["waiting_confirmation"]:
                lock_line += " (Баланс пополнен — нажмите /enable_lots)"
        return (
            f"🤖 KosellRentalBot v{__version__}\n"
            f"⏱ Аптайм: {s['uptime_human']}\n"
            f"🛒 FunPay: {s['funpay_username']}\n"
            f"💰 Баланс KOSell: {bal}{lock_line}\n"
            f"📦 Активных лотов: {s['active_lots']} / {s['managed_lots']}\n"
            f"💸 Выдано аренд: {s['delivered_orders']}\n"
            f"📈 Чистая прибыль: {s['total_profit']} {s['currency_symbol']}\n"
            f"🧠 ИИ-автоответчик: {'ВКЛ' if s['ai_enabled'] else 'ВЫКЛ'}\n"
            f"🔄 Последняя синхронизация:\n{s['last_sync_summary']}"
        )

    async def _tg_balance(self) -> str:
        st = await self.balance_monitor.check_balance()
        sym = self.balance_monitor.currency_symbol
        bal_str = f"{st.balance:.2f} {sym}" if st.balance is not None else "—"
        state = "🛑 Лоты заблокированы" if st.locked else "✅ В норме"
        return f"💰 Баланс KOSell: {bal_str}\nМинимум: {self.config.balance.min_balance:.2f} {sym}\nСтатус: {state}"

    async def _tg_sync(self) -> str:
        await self.balance_monitor.check_balance()
        await self.rental_manager.sync_all_games()
        return f"🔄 Синхронизация выполнена!\n{self.rental_manager.last_sync_summary}"

    async def _tg_confirm_enable(self) -> str:
        ok, msg = await self.balance_monitor.confirm_reactivation()
        return msg if ok else f"⚠️ {msg}"

    async def _tg_disable_all(self) -> str:
        count = await self.rental_manager.disable_all_managed_lots(reason_balance=False)
        return f"🛑 Отключено управляемых лотов: {count} шт."

    async def _tg_orders(self) -> str:
        orders = self.storage.get_recent_orders(limit=7)
        if not orders:
            return "📦 Выданных аренд пока нет."
        sym = self.balance_monitor.currency_symbol
        lines = ["📦 Последние заказы:"]
        for o in orders:
            profit = round(o.sale_price - o.cost_paid, 2)
            lines.append(
                f"• #{o.funpay_order_id} | {o.game_name} ({format_hours_ru(o.duration_hours)}) | "
                f"{o.status} | прибыль {profit:+.2f} {sym}"
            )
        return "\n".join(lines)

    async def _tg_toggle_ai(self, enabled: bool) -> str:
        self.ai_responder.set_enabled(enabled)
        if enabled and not self.config.ai_responder.api_key.strip():
            return "⚠️ ИИ включён, но не задан ai_responder.api_key в конфиге!"
        return f"🧠 ИИ-автоответчик {'ВКЛЮЧЁН ✅' if enabled else 'ВЫКЛЮЧЕН ⛔'}."

    # ---------- Background Loops ----------

    async def _balance_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.balance_monitor.check_balance()
            except Exception as exc:
                logger.error("Ошибка проверки баланса KOSell: %s", exc)
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self.config.balance.check_interval_seconds,
                )
            except asyncio.TimeoutError:
                pass

    async def _pending_orders_loop(self) -> None:
        """Safety sweep every 30s to catch any paid order that arrived while offline or during reconnect."""
        while not self._stop_event.is_set():
            try:
                await self.rental_manager.check_pending_paid_orders()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error("Ошибка проверки активных заказов: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=30.0)
            except asyncio.TimeoutError:
                pass

    async def _rental_expiry_loop(self) -> None:
        """Check active rentals every 30s for 15-min warnings and post-expiry confirm requests."""
        while not self._stop_event.is_set():
            try:
                await self.rental_manager.check_rental_expirations()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error("Ошибка проверки сроков аренды: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=30.0)
            except asyncio.TimeoutError:
                pass

    async def _sync_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.rental_manager.sync_all_games()
                await self.state_sync.backup_once()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error("Ошибка цикла синхронизации лотов: %s", exc)
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self.config.sync_interval_seconds,
                )
            except asyncio.TimeoutError:
                pass

    async def _state_backup_loop(self) -> None:
        """Periodic cloud SQLite backup every 4 minutes when HF_STATE_REPO is configured."""
        if not self.state_sync.is_enabled:
            return
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=240.0)
                break
            except asyncio.TimeoutError:
                pass
            try:
                await self.state_sync.backup_once()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Ошибка фонового сохранения БД: %s", exc)

    async def _keepalive_loop(self) -> None:
        """Ping external public health URL every 20 minutes to keep free PaaS ingress warm."""
        url = os.environ.get("KEEPALIVE_URL", "").strip()
        if not url:
            space_host = os.environ.get("SPACE_HOST", "").strip()
            render_url = os.environ.get("RENDER_EXTERNAL_URL", "").strip()
            if space_host:
                url = f"https://{space_host}/health"
            elif render_url:
                url = f"{render_url.rstrip('/')}/health"
        if not url:
            return
        async with httpx.AsyncClient(timeout=12.0, follow_redirects=True) as client:
            while not self._stop_event.is_set():
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=480.0)
                    break
                except asyncio.TimeoutError:
                    pass
                try:
                    await client.get(url)
                except asyncio.CancelledError:
                    break
                except Exception:
                    pass

    async def _funpay_runner_loop(self) -> None:
        while not self._stop_event.is_set():
            runner = self.funpay.create_runner(poll_interval=self.config.runner_delay_seconds)
            self._active_runner = runner
            try:
                logger.info("Запущен FunPay Runner (ожидание заказов и сообщений !код)...")
                async for event in runner.listen():
                    if self._stop_event.is_set():
                        runner.stop()
                        break
                    if isinstance(event, NewOrderEvent):
                        asyncio.create_task(self.rental_manager.handle_new_order_event(event))
                    elif isinstance(event, NewMessageEvent):
                        asyncio.create_task(self.rental_manager.handle_new_message_event(event))
            except asyncio.CancelledError:
                runner.stop()
                break
            except Exception as exc:
                logger.error("Сбой FunPay Runner: %s. Перезапуск через 10 секунд...", exc)
                err_txt = str(exc)
                if "UnauthorizedError" in type(exc).__name__ or "not authenticated" in err_txt.lower() or "userid=0" in err_txt.lower():
                    now_m = time.monotonic()
                    if now_m - getattr(self, "_last_auth_alert_at", 0.0) > 1800.0:
                        self._last_auth_alert_at = now_m
                        await self.notify_seller(
                            "🔑 ВНИМАНИЕ: FunPay разлогинил сессию (golden_key устарел, userId=0)!\n"
                            "Бот не видит чаты и заказы, пока не обновлён golden_key.",
                            None,
                        )
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=10.0)
                except asyncio.TimeoutError:
                    pass

    # ---------- Main Lifecycle ----------

    async def _max_runtime_timer(self, seconds: int) -> None:
        """Gracefully stop before CI/CD job timeout so state syncs cleanly and baton-pass triggers next run."""
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=float(seconds))
        except asyncio.TimeoutError:
            logger.info("Достигнут плановый цикл ротации воркера (%d сек) — сохраняю БД и передаю эстафету...", seconds)
            self.request_stop()

    def request_stop(self) -> None:
        self._stop_event.set()
        self.telegram.stop()
        runner = getattr(self, "_active_runner", None)
        if runner is not None:
            try:
                runner.stop()
            except Exception:
                pass
        for t in list(self._bg_tasks):
            if not t.done():
                t.cancel()

    async def run(self) -> None:
        if not self.config.funpay_golden_key.strip():
            raise ValueError("Не указан funpay_golden_key (в config.json или FUNPAY_GOLDEN_KEY).")
        if not self.config.kosell_api_key.strip():
            raise ValueError("Не указан kosell_api_key (в config.json или KOSELL_API_KEY).")

        if self.config.web.enabled:
            await self.web_server.start()

        try:
            try:
                await self.funpay.initialize()
            except Exception as auth_exc:
                await self.notify_seller(
                    f"🔑 Ошибка входа в FunPay (golden_key устарел / userId=0): {auth_exc}\n"
                    f"Обновите FunPay golden_key!",
                    None,
                )
                raise
            bal = await self.balance_monitor.check_balance()
            logger.info(
                "KOSell подключён. Текущий баланс: %.2f %s",
                bal.balance or 0.0,
                self.balance_monitor.currency_symbol,
            )

            await self.notify_seller(
                f"🚀 KosellRentalBot v{__version__} запущен!\n"
                f"FunPay: {self.funpay.username}\n"
                f"Баланс KOSell: {bal.balance:.2f} {self.balance_monitor.currency_symbol}",
                None,
            )

            # Start order listener, pending-order sweeper, lot sync, balance monitor & Telegram IN PARALLEL
            # so new orders & !код work from second 1 (never blocked by lot creation) and Stop is instant!
            self._bg_tasks = [
                asyncio.create_task(self._funpay_runner_loop(), name="funpay_runner"),
                asyncio.create_task(self._pending_orders_loop(), name="pending_orders"),
                asyncio.create_task(self._rental_expiry_loop(), name="rental_expiry"),
                asyncio.create_task(self._sync_loop(), name="sync_loop"),
                asyncio.create_task(self._balance_loop(), name="balance_loop"),
                asyncio.create_task(self.telegram.run_polling(), name="telegram_loop"),
                asyncio.create_task(self._state_backup_loop(), name="state_backup_loop"),
                asyncio.create_task(self._keepalive_loop(), name="keepalive_loop"),
            ]
            max_runtime = int(os.environ.get("MAX_RUNTIME_SECONDS", "0") or "0")
            if max_runtime > 60:
                self._bg_tasks.append(
                    asyncio.create_task(self._max_runtime_timer(max_runtime), name="max_runtime_timer")
                )

            await self._stop_event.wait()
            for task in self._bg_tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        except asyncio.CancelledError:
            self.request_stop()
            for task in self._bg_tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        finally:
            try:
                await self.state_sync.backup_once()
            except Exception:
                pass
            await self.web_server.stop()
            await self.telegram.aclose()
            await self.ai_responder.aclose()
            await self.kosell.aclose()
            await self.funpay.aclose()
            self.storage.close()
            logger.info("KosellRentalBot корректно остановлен.")


# ---------- Interactive Windows Console Menu & Setup Wizard ----------


def _prompt(label: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    val = input(f"{label}{suffix}: ").strip()
    return val if val else default


async def _search_kosell_games(config_path: Path) -> None:
    cfg = load_config(config_path)
    api_key = cfg.kosell_api_key.strip() or _prompt("Введите KOSell API Key")
    if not api_key:
        print(Fore.RED + "API-ключ не задан." + Style.RESET_ALL)
        return
    query = _prompt("Поиск игры по названию (Enter — показать первые 30 игр)", "")
    async with KOSellClient(api_key, base_url=cfg.kosell_base_url) as client:
        try:
            products = await client.list_products(search=query or None, currency=cfg.balance.currency)
        except Exception as exc:
            print(Fore.RED + f"Ошибка KOSell API: {exc}" + Style.RESET_ALL)
            return

    if not products:
        print(Fore.YELLOW + "Игры не найдены." + Style.RESET_ALL)
        return

    print(Fore.CYAN + f"\nНайдено игр: {len(products)} (показано до 30):\n" + Style.RESET_ALL)
    print(f"{'ID':>6} | {'Название':<34} | {'₽/час':>7} | {'Доступно':>8} | {'Мин-Макс ч'}")
    print("-" * 78)
    for p in products[:30]:
        print(
            f"{p.id:>6} | {p.name[:34]:<34} | {p.price_per_hour_rub:>7.2f} | "
            f"{p.available_accounts:>8} | {p.min_hours}-{p.max_hours}"
        )


async def _test_connections(config_path: Path) -> None:
    cfg = load_config(config_path)
    print(Fore.CYAN + "\nПроверка подключений..." + Style.RESET_ALL)
    if cfg.kosell_api_key:
        async with KOSellClient(cfg.kosell_api_key, base_url=cfg.kosell_base_url) as k:
            try:
                bal = await k.get_balance()
                print(
                    Fore.GREEN
                    + f"✅ KOSell OK: {bal.username} | RUB: {bal.balance_rub:.2f} ₽ | USD: {bal.balance_usd:.2f} $"
                    + Style.RESET_ALL
                )
            except Exception as exc:
                print(Fore.RED + f"❌ KOSell ошибка: {exc}" + Style.RESET_ALL)
    else:
        print(Fore.YELLOW + "⚠️ kosell_api_key не заполнен." + Style.RESET_ALL)

    if cfg.funpay_golden_key:
        fp = FunPayService(
            cfg.funpay_golden_key,
            currency=cfg.balance.currency,
            proxy=cfg.funpay_proxy,
        )
        try:
            uid, uname = await fp.initialize()
            print(Fore.GREEN + f"✅ FunPay OK: {uname} (ID: {uid})" + Style.RESET_ALL)
        except Exception as exc:
            print(Fore.RED + f"❌ FunPay ошибка: {exc}" + Style.RESET_ALL)
        finally:
            await fp.aclose()
    else:
        print(Fore.YELLOW + "⚠️ funpay_golden_key не заполнен." + Style.RESET_ALL)


def _run_setup_wizard(config_path: Path) -> None:
    cfg = load_config(config_path)
    print(Fore.CYAN + "\n=== Мастер настройки KosellRentalBot ===" + Style.RESET_ALL)
    print("Нажмите Enter, чтобы оставить текущее значение.\n")

    cfg.funpay_golden_key = _prompt("1. FunPay golden_key (из cookie браузера)", cfg.funpay_golden_key)
    cfg.kosell_api_key = _prompt("2. KOSell API Key (из личного кабинета ru.kosell.store)", cfg.kosell_api_key)
    proxy_in = _prompt("3. Прокси для FunPay (необязательно, например socks5://...)", cfg.funpay_proxy or "")
    cfg.funpay_proxy = proxy_in or None

    print(Fore.CYAN + "\n--- Контроль баланса KOSell ---" + Style.RESET_ALL)
    cfg.balance.min_balance = float(
        _prompt("Минимальный баланс ₽ (ниже него все лоты отключаются)", str(cfg.balance.min_balance))
    )
    thresholds_str = ",".join(str(int(x)) for x in cfg.balance.warning_thresholds)
    raw_th = _prompt("Пороги уведомлений через запятую (₽)", thresholds_str)
    cfg.balance.warning_thresholds = sorted(
        {float(x.strip()) for x in raw_th.split(",") if x.strip()},
        reverse=True,
    )
    auto_re = _prompt(
        "Включать лоты автоматически после пополнения? (y = авто / n = по подтверждению)",
        "y" if cfg.balance.auto_reactivate_after_topup else "n",
    )
    cfg.balance.auto_reactivate_after_topup = auto_re.lower().startswith("y")

    print(Fore.CYAN + "\n--- Наценки для фиксированных сроков (1, 3, 6, 12, 24 ч) ---" + Style.RESET_ALL)
    edit_markups = _prompt("Настроить наценки сейчас? (y/n)", "n").lower().startswith("y")
    if edit_markups:
        for h in FIXED_DURATIONS:
            cur = cfg.pricing.markups[str(h)]
            pct = float(_prompt(f"  {format_hours_ru(h)} — наценка %", str(cur.percent)))
            fix = float(_prompt(f"  {format_hours_ru(h)} — фикс. добавка ₽", str(cur.fixed)))
            cfg.pricing.markups[str(h)] = MarkupItemConfig(percent=pct, fixed=fix)

    print(Fore.CYAN + "\n--- Telegram-управление 24/7 (рекомендуется!) ---" + Style.RESET_ALL)
    tg_token = _prompt("Telegram Bot Token (от @BotFather, Enter чтобы пропустить)", cfg.telegram.bot_token)
    if tg_token:
        cfg.telegram.bot_token = tg_token
        cfg.telegram.enabled = True
        cur_ids = ",".join(map(str, cfg.telegram.admin_chat_ids))
        raw_ids = _prompt("Ваш Telegram Chat ID (можно узнать у @userinfobot)", cur_ids)
        cfg.telegram.admin_chat_ids = [
            int(x.strip()) for x in raw_ids.split(",") if x.strip().lstrip("-").isdigit()
        ]

    print(Fore.CYAN + "\n--- ИИ-автоответчик в чате FunPay (опционально) ---" + Style.RESET_ALL)
    ai_enable = _prompt(
        "Включить ИИ-автоответчик в чате FunPay? (y/n)",
        "y" if cfg.ai_responder.enabled else "n",
    ).lower().startswith("y")
    cfg.ai_responder.enabled = ai_enable
    if ai_enable:
        prov = _prompt("Провайдер ИИ (gemini / openai_compatible)", cfg.ai_responder.provider)
        cfg.ai_responder.provider = "openai_compatible" if prov == "openai_compatible" else "gemini"
        cfg.ai_responder.api_key = _prompt("API-ключ ИИ (Google AI Studio / Groq / OpenRouter)", cfg.ai_responder.api_key)
        cfg.ai_responder.model = _prompt("Модель ИИ", cfg.ai_responder.model)

    print(Fore.CYAN + "\n--- Базовые лоты (1 час аренды) ---" + Style.RESET_ALL)
    print(f"Сейчас в конфиге игр: {len(cfg.games)}")
    while _prompt("Добавить базовый лот игры? (y/n)", "y" if not cfg.games else "n").lower().startswith("y"):
        lot_id = int(_prompt("ID базового лота на FunPay (из ссылки offerEdit?offer=XXXXX)"))
        pid_raw = _prompt("ID игры на KOSell (если не знаете — Enter и введите название)", "")
        pid = int(pid_raw) if pid_raw.isdigit() else None
        gname = _prompt("Название игры (как на KOSell, например Cyberpunk 2077)", "")
        cfg.games.append(
            GameLotMapping(
                name=gname,
                base_lot_id=lot_id,
                kosell_product_id=pid,
                kosell_search=gname,
            )
        )

    save_config(cfg, config_path)
    print(Fore.GREEN + f"\n✅ Настройки сохранены в {config_path.resolve()}!" + Style.RESET_ALL)


def _print_cloud_help() -> None:
    print(
        Fore.YELLOW
        + "\n=== Как сделать, чтобы бот работал 24/7 даже при ВЫКЛЮЧЕННОМ ПК ===\n"
        + Style.RESET_ALL
        + "Обычный .exe или .cmd на вашем компьютере физически не может работать,\n"
        "когда компьютер выключен (нет питания и интернета).\n\n"
        "Чтобы бот работал 24/7 круглосуточно без вашего ПК, его нужно запустить\n"
        "на бесплатном облачном сервере (это занимает 5 минут):\n"
        "  1. Залейте эту папку в приватный репозиторий GitHub.\n"
        "  2. Подключите репозиторий к бесплатному хостингу Render / Koyeb / Hugging Face Spaces\n"
        "     (файлы Dockerfile и render.yaml уже готовы внутри этой папки!).\n"
        "  3. В настройках хостинга вставьте ключи FUNPAY_GOLDEN_KEY и KOSELL_API_KEY.\n"
        "  4. (Для Render) Добавьте бесплатный пинг /health раз в 5 мин в UptimeRobot.\n"
        "  5. Управляйте ботом 24/7 с телефона через Telegram!\n\n"
        "Подробная пошаговая инструкция лежит рядом в файле: DEPLOY_24_7.md\n"
    )


async def _run_bot(config_path: Path) -> None:
    cfg = load_config(config_path)
    _configure_logging(cfg.log_level, Path(cfg.data_dir))
    app = KosellRentalBotApp(cfg)

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, app.request_stop)
        except NotImplementedError:
            pass

    try:
        await app.run()
    except KeyboardInterrupt:
        app.request_stop()


def _interactive_menu(config_path: Path) -> None:
    colorama_init(autoreset=True)
    while True:
        cfg_exists = config_path.exists()
        print(Fore.CYAN + f"\n╔══════════════════════════════════════════════╗")
        print(f"║        KosellRentalBot v{__version__:<21}║")
        print(f"║   FunPay + KOSell автоаренда + ИИ-ответчик   ║")
        print(f"╚══════════════════════════════════════════════╝" + Style.RESET_ALL)
        if not cfg_exists:
            print(Fore.YELLOW + "⚠️ Файл config.json ещё не создан — начните с пункта 2." + Style.RESET_ALL)
        print("1. 🚀 Запустить бота (локально)")
        print("2. ⚙️  Мастер настройки (ключи, игры, наценки, баланс, ИИ, Telegram)")
        print("3. 🎮 Поиск игр и ID в каталоге KOSell")
        print("4. 🔌 Проверить подключение к FunPay и KOSell")
        print("5. ☁️  Как запустить 24/7 при ВЫКЛЮЧЕННОМ ПК (бесплатный хостинг)")
        print("0. ❌ Выход")

        choice = input("\nВыберите пункт: ").strip()
        if choice == "1":
            try:
                asyncio.run(_run_bot(config_path))
            except KeyboardInterrupt:
                print("\nБот остановлен пользователем.")
            except Exception as exc:
                print(Fore.RED + f"\n❌ Ошибка запуска: {exc}" + Style.RESET_ALL)
                input("\nНажмите Enter, чтобы вернуться в меню...")
        elif choice == "2":
            _run_setup_wizard(config_path)
            input("\nНажмите Enter для продолжения...")
        elif choice == "3":
            asyncio.run(_search_kosell_games(config_path))
            input("\nНажмите Enter для продолжения...")
        elif choice == "4":
            asyncio.run(_test_connections(config_path))
            input("\nНажмите Enter для продолжения...")
        elif choice == "5":
            _print_cloud_help()
            input("\nНажмите Enter для продолжения...")
        elif choice == "0":
            break


def main() -> None:
    parser = argparse.ArgumentParser(description="KosellRentalBot — FunPay + KOSell automation")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument("--run", action="store_true", help="Run bot immediately (headless/cloud mode)")
    parser.add_argument("--menu", action="store_true", help="Open interactive console menu")
    parser.add_argument("--setup", action="store_true", help="Run interactive setup wizard")
    parser.add_argument("--search-games", action="store_true", help="Search KOSell rental catalog")
    args = parser.parse_args()

    config_path = Path(args.config)

    if args.setup:
        colorama_init(autoreset=True)
        _run_setup_wizard(config_path)
        return

    if args.search_games:
        colorama_init(autoreset=True)
        asyncio.run(_search_kosell_games(config_path))
        return

    # Auto-detect headless/cloud deployment (Docker, Render, Koyeb, HF Spaces, etc.)
    is_cloud = bool(
        os.environ.get("PORT")
        or os.environ.get("RENDER")
        or os.environ.get("KOYEB_APP_NAME")
        or os.environ.get("SPACE_ID")
        or (os.environ.get("FUNPAY_GOLDEN_KEY") and os.environ.get("KOSELL_API_KEY"))
        or not sys.stdin.isatty()
    )

    if args.run or (is_cloud and not args.menu):
        asyncio.run(_run_bot(config_path))
    else:
        _interactive_menu(config_path)


if __name__ == "__main__":
    main()
