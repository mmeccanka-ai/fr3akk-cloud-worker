"""Application configuration with JSON file + environment variable overrides."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.pricing import ALL_DURATIONS, DEFAULT_TEMPLATE_DURATIONS, MarkupRule


class MarkupItemConfig(BaseModel):
    """Markup config for one duration (percentage + optional fixed rubles)."""

    percent: float = Field(default=50.0, ge=0.0, le=1000.0)
    fixed: float = Field(default=0.0, ge=0.0)

    def to_rule(self) -> MarkupRule:
        return MarkupRule(percent=self.percent, fixed=self.fixed)


def _default_markups() -> dict[str, MarkupItemConfig]:
    return {
        str(h): MarkupItemConfig(percent=50.0, fixed=0.0)
        for h in ALL_DURATIONS
    }


class LotTemplateConfig(BaseModel):
    """Template settings for auto-creating lots for every selected KOSell game."""

    enabled: bool = Field(
        default=True,
        description="Use this template to auto-create lots for games without a manual base_lot_id",
    )
    category_mode: Literal["auto_per_game", "fixed"] = Field(
        default="auto_per_game",
        description="auto_per_game = pick matching FunPay category+subcategory per game; fixed = use one chosen subcategory",
    )
    preferred_subcategory: Literal["accounts", "rental", "offline"] = Field(
        default="accounts",
        description="Which subcategory inside each game category to select automatically",
    )
    only_funpay_category_games: bool = Field(
        default=True,
        description="Only list/create lots for KOSell games that have a matching category on FunPay",
    )
    category_id: int | None = Field(
        default=None,
        description="Selected FunPay category ID (for fixed mode)",
    )
    subcategory_id: int | None = Field(
        default=None,
        description="Selected FunPay subcategory node_id (for fixed mode)",
    )
    template_lot_id: int | None = Field(
        default=None,
        description="Optional existing FunPay offer ID to copy category/custom fields from",
    )
    title_template_ru: str = Field(
        default="【{emoji}FR3AKK{emoji}】⋆⟡{game} АРЕНДА {hours_text}⟡⋆ 【{emoji}】⋆⟡АВТОВЫДАЧА 24/7⟡⋆"
    )
    title_template_en: str = Field(
        default="【{emoji}FR3AKK{emoji}】⋆⟡{game} RENTAL {hours_en}⟡⋆ 【{emoji}】⋆⟡AUTO DELIVERY 24/7⟡⋆"
    )
    description_template_ru: str = Field(
        default=(
            "🔥 Магазин FR3AKK — автоматическая аренда Steam-аккаунтов 24/7!\n\n"
            "🎮 Игра: {game}\n"
            "⏳ Срок аренды: {hours_text}\n"
            "⚡ Моментальная выдача логина и пароля в чат сразу после оплаты.\n"
            "📲 Код Steam Guard приходит автоматически — просто напишите !код в чат.\n\n"
            "📌 Правила аренды (FR3AKK):\n"
            "• Запрещено менять данные, почту и пароль аккаунта.\n"
            "• Запрещено использовать читы и стороннее ПО.\n"
            "• По любым вопросам пишите в чат — всегда поможем!"
        )
    )
    description_template_en: str = Field(
        default=(
            "🔥 FR3AKK Store — 24/7 instant Steam account rental!\n\n"
            "🎮 Game: {game}\n"
            "⏳ Duration: {hours_en}\n"
            "⚡ Instant automatic delivery right after payment.\n"
            "📲 Type !code in chat to get your Steam Guard code automatically."
        )
    )
    durations: list[int] = Field(
        default_factory=lambda: list(DEFAULT_TEMPLATE_DURATIONS),
        description="Rental durations (hours) to auto-create: subset of 1, 3, 6, 12, 24, 48, 96",
    )
    auto_all_available_games: bool = Field(
        default=False,
        description="If True, automatically create/sync lots for EVERY eligible game on KOSell",
    )
    default_lot_amount: int = Field(default=10, ge=1)

    @field_validator("durations")
    @classmethod
    def _validate_durations(cls, value: list[int]) -> list[int]:
        allowed = set(ALL_DURATIONS)
        cleaned = sorted({int(h) for h in value if int(h) in allowed})
        invalid = [int(h) for h in value if int(h) not in allowed]
        if invalid:
            raise ValueError(
                f"Допустимые сроки аренды: {', '.join(map(str, ALL_DURATIONS))} ч. "
                f"Недопустимо: {invalid}"
            )
        return cleaned or list(DEFAULT_TEMPLATE_DURATIONS)


class GameLotMapping(BaseModel):
    """Links a KOSell game to either a FunPay base lot or a matched FunPay category/subcategory."""

    name: str = Field(default="", description="Human-readable game name")
    base_lot_id: int = Field(
        default=0,
        ge=0,
        description="FunPay offer ID of the 1-hour base lot (0 = create all lots from template)",
    )
    kosell_product_id: int | None = Field(
        default=None,
        description="KOSell product ID (if omitted, matched by kosell_search or name)",
    )
    kosell_search: str = Field(
        default="",
        description="Game search name on KOSell if kosell_product_id is not set",
    )
    funpay_category_id: int | None = Field(default=None)
    funpay_category_name: str = Field(default="")
    funpay_subcategory_id: int | None = Field(default=None)
    funpay_subcategory_name: str = Field(default="")
    enabled: bool = Field(default=True)
    lot_amount: int = Field(
        default=10,
        ge=1,
        description="Stock amount set on FunPay lots when accounts are available",
    )
    custom_markups: dict[str, MarkupItemConfig] | None = Field(
        default=None,
        description="Optional per-game markup override",
    )


class BalanceConfig(BaseModel):
    """KOSell balance monitoring & safety lock settings."""

    currency: Literal["RUB", "USD"] = Field(default="RUB")
    min_balance: float = Field(
        default=50.0,
        ge=0.0,
        description="Disable all managed lots when balance falls below this value",
    )
    warning_thresholds: list[float] = Field(
        default_factory=lambda: [500.0, 250.0, 200.0, 150.0, 100.0],
        description="Descending balance thresholds that trigger seller notifications",
    )
    auto_reactivate_after_topup: bool = Field(
        default=True,
        description="True = auto re-enable lots after balance top-up; False = wait for seller confirmation",
    )
    check_interval_seconds: int = Field(default=45, ge=15, le=3600)

    @field_validator("warning_thresholds")
    @classmethod
    def _sort_thresholds(cls, value: list[float]) -> list[float]:
        return sorted({float(v) for v in value if float(v) > 0}, reverse=True)


class PricingConfig(BaseModel):
    """Global markup and rounding settings for durations 1, 3, 6, 12, 24, 48, 96h."""

    markups: dict[str, MarkupItemConfig] = Field(default_factory=_default_markups)
    min_profit: float = Field(default=5.0, ge=0.0)
    round_step: float = Field(default=1.0, ge=0.01)
    funpay_fee_percent: float = Field(default=0.0, ge=0.0, le=50.0)
    max_cost_ratio: float = Field(
        default=1.0,
        ge=0.5,
        le=2.0,
        description="Safety cap: max KOSell debit relative to FunPay order price (1.0 = never lose money)",
    )
    sync_base_lot_price_to_kosell: bool = Field(
        default=True,
        description="Keep base lot price synced with KOSell markup; manual edits propagate to derived lots",
    )

    @field_validator("markups")
    @classmethod
    def _validate_durations(
        cls, value: dict[str, MarkupItemConfig]
    ) -> dict[str, MarkupItemConfig]:
        defaults = _default_markups()
        allowed_keys = {str(h) for h in ALL_DURATIONS}
        extra = set(value.keys()) - allowed_keys
        if extra:
            raise ValueError(
                f"Допустимые сроки аренды ({', '.join(map(str, ALL_DURATIONS))} ч). "
                f"Недопустимые ключи в markups: {', '.join(sorted(extra))}"
            )
        cleaned: dict[str, MarkupItemConfig] = {}
        for h in ALL_DURATIONS:
            key = str(h)
            cleaned[key] = value.get(key, defaults[key])
        return cleaned


class AIResponderConfig(BaseModel):
    """Auto-responder in FunPay buyer chats (built-in smart rules + optional Gemini/Groq AI)."""

    enabled: bool = Field(default=True)
    smart_fallback_enabled: bool = Field(
        default=True,
        description="Reply automatically using built-in FR3AKK assistant rules when no AI API key is set",
    )
    provider: Literal["gemini", "openai_compatible"] = Field(default="gemini")
    api_key: str = Field(default="")
    model: str = Field(default="gemini-2.5-flash")
    base_url: str = Field(
        default="https://api.groq.com/openai/v1",
        description="Used when provider='openai_compatible' (Groq, OpenRouter, OpenAI, etc.)",
    )
    system_prompt: str = Field(
        default=(
            "Ты вежливый и краткий помощник продавца аренды Steam-аккаунтов на FunPay. "
            "Отвечай на русском языке, коротко (1-4 предложения), без выдумывания фактов. "
            "Доступные сроки аренды: 3, 6, 12, 24, 48 и 96 часов (и 1 час, если указан в каталоге). "
            "После оплаты аккаунт выдаётся автоматически в чат, а код Steam Guard можно "
            "получить командой !код прямо в этом чате. "
            "Если покупатель просит возврат, жалуется на бан/невалид или требует человека — "
            "вежливо скажи, что позвал продавца, и добавь в конец ответа тег [CALL_SELLER]."
        )
    )
    cooldown_seconds: int = Field(default=12, ge=2, le=300)
    max_history_messages: int = Field(default=8, ge=2, le=30)
    reply_only_without_active_rental: bool = Field(default=False)


class TelegramConfig(BaseModel):
    """Telegram bot for 24/7 notifications and remote control."""

    enabled: bool = Field(default=False)
    bot_token: str = Field(default="")
    admin_chat_ids: list[int] = Field(default_factory=list)


class DeliveryMessagesConfig(BaseModel):
    """Customizable Russian chat templates for FunPay buyers."""

    account_issued: str = Field(
        default=(
            "✅ Спасибо за покупку! Ваша аренда готова:\n"
            "🎮 Игра: {game}\n"
            "⏳ Срок: {hours_text} (до {expires_at})\n"
            "🔑 Логин Steam: {login}\n"
            "🔐 Пароль Steam: {password}\n"
            "🧾 Номер аренды: {rental_number}\n\n"
            "📲 Чтобы получить код Steam Guard, просто напишите в этот чат: !код\n"
            "⭐ Если всё понравилось — не забудьте подтвердить заказ и оставить отзыв!"
        )
    )
    preparing_account: str = Field(
        default="⏳ Оплата получена! Подготавливаю и проверяю аккаунт для «{game}» ({hours_text}), это займёт 10–30 секунд..."
    )
    delivery_failed_buyer: str = Field(
        default=(
            "⚠️ Возникла временная задержка при автоматической выдаче аккаунта ({game}). "
            "Продавец уже получил уведомление и скоро поможет вам в этом чате!"
        )
    )


class WebServerConfig(BaseModel):
    """Built-in healthcheck & status dashboard server for 24/7 cloud hosts."""

    enabled: bool = Field(default=True)
    host: str = Field(default="0.0.0.0")
    port: int = Field(default=8080, ge=1, le=65535)


class BotConfig(BaseModel):
    """Root configuration model for KosellRentalBot."""

    funpay_golden_key: str = Field(default="")
    funpay_proxy: str | None = Field(default=None)
    funpay_user_agent: str | None = Field(default=None)

    kosell_api_key: str = Field(default="")
    kosell_base_url: str = Field(default="https://ru.kosell.store/api/v1")
    kosell_verify_before_issue: bool = Field(
        default=True,
        description="Ask KOSell to verify account login & game before sending credentials",
    )

    sync_interval_seconds: int = Field(default=60, ge=20, le=3600)
    runner_delay_seconds: float = Field(default=4.0, ge=2.0, le=30.0)
    freeze_lot_changes: bool = Field(
        default=False,
        description="Pause all automatic adding, deleting, and editing of FunPay lots",
    )
    data_dir: str = Field(default="data")
    log_level: str = Field(default="INFO")

    template: LotTemplateConfig = Field(default_factory=LotTemplateConfig)
    pricing: PricingConfig = Field(default_factory=PricingConfig)
    balance: BalanceConfig = Field(default_factory=BalanceConfig)
    ai_responder: AIResponderConfig = Field(default_factory=AIResponderConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    messages: DeliveryMessagesConfig = Field(default_factory=DeliveryMessagesConfig)
    web: WebServerConfig = Field(default_factory=WebServerConfig)
    games: list[GameLotMapping] = Field(default_factory=list)


def _apply_env_overrides(data: dict) -> dict:
    """Apply environment variables for cloud deployments (Render, Koyeb, HF Spaces, Docker)."""
    env = os.environ

    # Apply BOT_CONFIG_JSON first so individual secret env vars always win.
    if env.get("BOT_CONFIG_JSON"):
        override = json.loads(env["BOT_CONFIG_JSON"])
        if isinstance(override, dict):
            data.update(override)

    # Guard against Windows absolute paths (e.g. C:\Users\...) when running on Linux/Docker
    if os.name != "nt":
        raw_data_dir = str(data.get("data_dir", "") or "")
        if "\\" in raw_data_dir or ":" in raw_data_dir:
            data["data_dir"] = "data"

    if env.get("FUNPAY_GOLDEN_KEY"):
        data["funpay_golden_key"] = env["FUNPAY_GOLDEN_KEY"].strip()
    if env.get("FUNPAY_PROXY"):
        data["funpay_proxy"] = env["FUNPAY_PROXY"].strip()
    if env.get("KOSELL_API_KEY"):
        data["kosell_api_key"] = env["KOSELL_API_KEY"].strip()
    if env.get("KOSELL_BASE_URL"):
        data["kosell_base_url"] = env["KOSELL_BASE_URL"].strip()
    if env.get("LOG_LEVEL"):
        data["log_level"] = env["LOG_LEVEL"].strip().upper()
    if env.get("DATA_DIR"):
        data["data_dir"] = env["DATA_DIR"].strip()
    if env.get("FREEZE_LOT_CHANGES"):
        data["freeze_lot_changes"] = env["FREEZE_LOT_CHANGES"].strip().lower() in ("1", "true", "yes")

    if env.get("PORT"):
        data.setdefault("web", {})["port"] = int(env["PORT"])
        data.setdefault("web", {})["host"] = env.get("IP", "0.0.0.0").strip() or "0.0.0.0"
        data.setdefault("web", {})["enabled"] = True

    if env.get("TELEGRAM_BOT_TOKEN"):
        tg = data.setdefault("telegram", {})
        tg["bot_token"] = env["TELEGRAM_BOT_TOKEN"].strip()
        tg["enabled"] = True
    if env.get("TELEGRAM_ADMIN_IDS"):
        ids = [
            int(x.strip())
            for x in env["TELEGRAM_ADMIN_IDS"].split(",")
            if x.strip().lstrip("-").isdigit()
        ]
        if ids:
            data.setdefault("telegram", {})["admin_chat_ids"] = ids

    if env.get("AI_API_KEY"):
        ai = data.setdefault("ai_responder", {})
        ai["api_key"] = env["AI_API_KEY"].strip()
        if env.get("AI_ENABLED", "").lower() in ("1", "true", "yes"):
            ai["enabled"] = True
    if env.get("AI_PROVIDER"):
        data.setdefault("ai_responder", {})["provider"] = env["AI_PROVIDER"].strip()
    if env.get("AI_MODEL"):
        data.setdefault("ai_responder", {})["model"] = env["AI_MODEL"].strip()
    if env.get("AI_BASE_URL"):
        data.setdefault("ai_responder", {})["base_url"] = env["AI_BASE_URL"].strip()

    return data


def load_config(config_path: Path | str = "config.json") -> BotConfig:
    """Load config from JSON file and apply environment overrides."""
    path = Path(config_path)
    raw: dict = {}
    if path.exists():
        raw = json.loads(path.read_text(encoding="utf-8"))
    raw = _apply_env_overrides(raw)
    return BotConfig.model_validate(raw)


def save_config(config: BotConfig, config_path: Path | str = "config.json") -> Path:
    """Persist BotConfig to disk cleanly with UTF-8 Russian text."""
    path = Path(config_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(config.model_dump(mode="json"), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return path


def export_cloud_config_json(config: BotConfig) -> str:
    """Export compact JSON without secrets or OS-specific paths, ready for cloud BOT_CONFIG_JSON."""
    data = config.model_dump(mode="json")
    data["data_dir"] = "data"
    if isinstance(data.get("web"), dict):
        data["web"]["enabled"] = True
        data["web"]["host"] = "0.0.0.0"
    data.pop("funpay_golden_key", None)
    data.pop("kosell_api_key", None)
    if isinstance(data.get("telegram"), dict):
        data["telegram"]["bot_token"] = ""
    if isinstance(data.get("ai_responder"), dict):
        data["ai_responder"]["api_key"] = ""
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))
