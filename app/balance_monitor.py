"""KOSell wallet balance monitor with tiered alerts and low-balance lot protection."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.config import BalanceConfig
from app.kosell_client import KOSellClient
from app.storage import BotStorage

logger = logging.getLogger("KosellBot.BalanceMonitor")

_KV_TRIGGERED = "balance_triggered_thresholds"
_KV_LOCKED = "balance_locked"
_KV_WAITING_CONFIRM = "balance_waiting_confirm"
_KV_LAST_BALANCE = "balance_last_value"


@dataclass
class BalanceStatus:
    balance: float | None
    currency: str
    locked: bool
    waiting_confirmation: bool
    triggered_thresholds: list[float]


class BalanceMonitor:
    """Monitors KOSell wallet balance, alerts on thresholds, and protects against empty-balance orders."""

    def __init__(
        self,
        config: BalanceConfig,
        kosell: KOSellClient,
        storage: BotStorage,
        *,
        notify: Callable[[str, str | None], Awaitable[None]],
        disable_all_lots: Callable[[], Awaitable[int]],
        enable_lots: Callable[[], Awaitable[int]],
    ) -> None:
        self.config = config
        self.kosell = kosell
        self.storage = storage
        self._notify = notify
        self._disable_all_lots = disable_all_lots
        self._enable_lots = enable_lots

    @property
    def currency_symbol(self) -> str:
        return "$" if self.config.currency.upper() == "USD" else "₽"

    @property
    def is_locked(self) -> bool:
        return bool(self.storage.get_kv(_KV_LOCKED, False))

    @property
    def is_waiting_confirmation(self) -> bool:
        return bool(self.storage.get_kv(_KV_WAITING_CONFIRM, False))

    @property
    def last_balance(self) -> float | None:
        val = self.storage.get_kv(_KV_LAST_BALANCE, None)
        return float(val) if val is not None else None

    def get_status(self) -> BalanceStatus:
        return BalanceStatus(
            balance=self.last_balance,
            currency=self.config.currency,
            locked=self.is_locked,
            waiting_confirmation=self.is_waiting_confirmation,
            triggered_thresholds=list(self.storage.get_kv(_KV_TRIGGERED, [])),
        )

    async def check_balance(self) -> BalanceStatus:
        """Fetch live balance from KOSell and execute threshold/lock/reactivation rules."""
        bal = await self.kosell.get_balance()
        current = round(bal.for_currency(self.config.currency), 2)
        self.storage.set_kv(_KV_LAST_BALANCE, current)

        sym = self.currency_symbol
        min_bal = float(self.config.min_balance)
        thresholds = sorted(
            [float(t) for t in self.config.warning_thresholds if float(t) > min_bal],
            reverse=True,
        )
        triggered: list[float] = [float(x) for x in self.storage.get_kv(_KV_TRIGGERED, [])]
        locked = self.is_locked
        waiting_confirm = self.is_waiting_confirmation

        # 1. Reset triggered warning thresholds that balance has risen above.
        remaining_triggered = [t for t in triggered if current <= t]
        if len(remaining_triggered) != len(triggered):
            triggered = remaining_triggered
            self.storage.set_kv(_KV_TRIGGERED, triggered)

        # 2. Check minimum balance emergency cutoff.
        if current < min_bal:
            if not locked:
                self.storage.set_kv(_KV_LOCKED, True)
                self.storage.set_kv(_KV_WAITING_CONFIRM, False)
                # Mark all warning thresholds as passed so they don't spam separately
                self.storage.set_kv(_KV_TRIGGERED, thresholds)
                disabled_count = await self._disable_all_lots()
                msg = (
                    f"🛑 Недостаточно средств на счёте Kosell!\n"
                    f"Текущий баланс: {current:.2f} {sym} (минимум: {min_bal:.2f} {sym}).\n"
                    f"Все управляемые лоты отключены ({disabled_count} шт.), чтобы не принимать заказы, которые нечем оплатить.\n"
                    f"Пополните кошелёк на сайте Kosell."
                )
                logger.warning(msg.replace("\n", " "))
                await self._notify(msg, None)
            return self.get_status()

        # 3. Balance is >= min_balance. Check recovery from lock state.
        if locked:
            if self.config.auto_reactivate_after_topup:
                self.storage.set_kv(_KV_LOCKED, False)
                self.storage.set_kv(_KV_WAITING_CONFIRM, False)
                enabled_count = await self._enable_lots()
                msg = (
                    f"✅ Баланс Kosell пополнен: {current:.2f} {sym}.\n"
                    f"Лоты автоматически включены обратно ({enabled_count} шт. обновлено)."
                )
                logger.info(msg.replace("\n", " "))
                await self._notify(msg, None)
            elif not waiting_confirm:
                self.storage.set_kv(_KV_WAITING_CONFIRM, True)
                msg = (
                    f"💰 Баланс Kosell пополнен до {current:.2f} {sym} "
                    f"(выше минимума {min_bal:.2f} {sym}).\n"
                    f"Лоты всё ещё выключены и ждут вашего подтверждения.\n"
                    f"Нажмите кнопку ниже или отправьте /enable_lots, чтобы включить их обратно."
                )
                logger.info(msg.replace("\n", " "))
                await self._notify(msg, "confirm_enable_lots")
            return self.get_status()

        # 4. Normal tiered warning notifications (e.g. 250 ₽ -> 200 ₽ -> 150 ₽ -> 100 ₽).
        newly_crossed = [t for t in thresholds if current <= t and t not in triggered]
        if newly_crossed:
            triggered = sorted(set(triggered) | set(newly_crossed), reverse=True)
            self.storage.set_kv(_KV_TRIGGERED, triggered)
            lowest_crossed = min(newly_crossed)
            msg = (
                f"⚠️ На счёте Kosell осталось {current:.2f} {sym} "
                f"(порог {lowest_crossed:.0f} {sym}).\n"
                f"При падении ниже {min_bal:.0f} {sym} все лоты будут автоматически отключены."
            )
            logger.warning(msg.replace("\n", " "))
            await self._notify(msg, None)

        return self.get_status()

    async def confirm_reactivation(self) -> tuple[bool, str]:
        """Manually confirm re-enabling lots after balance top-up."""
        bal = await self.kosell.get_balance()
        current = round(bal.for_currency(self.config.currency), 2)
        self.storage.set_kv(_KV_LAST_BALANCE, current)
        sym = self.currency_symbol

        if current < float(self.config.min_balance):
            return (
                False,
                f"Баланс всё ещё слишком низкий: {current:.2f} {sym} "
                f"(нужно минимум {self.config.min_balance:.2f} {sym}).",
            )

        self.storage.set_kv(_KV_LOCKED, False)
        self.storage.set_kv(_KV_WAITING_CONFIRM, False)
        remaining = [
            float(t)
            for t in self.config.warning_thresholds
            if float(t) > float(self.config.min_balance) and current <= float(t)
        ]
        self.storage.set_kv(_KV_TRIGGERED, sorted(remaining, reverse=True))

        enabled_count = await self._enable_lots()
        return (
            True,
            f"✅ Лоты включены обратно ({enabled_count} шт. обновлено). "
            f"Текущий баланс Kosell: {current:.2f} {sym}.",
        )
