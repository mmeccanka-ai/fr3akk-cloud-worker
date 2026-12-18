"""Pricing, supported rental durations, and lot text templating."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

# Supported rental durations (hours). Default active set for template creation: 3/6/12/24/48/96.
ALL_DURATIONS: tuple[int, ...] = (1, 3, 6, 12, 24, 48, 96)
DEFAULT_TEMPLATE_DURATIONS: tuple[int, ...] = (3, 6, 12, 24, 48, 96)
FIXED_DURATIONS: tuple[int, ...] = ALL_DURATIONS
BASE_DURATION: int = 1
DERIVED_DURATIONS: tuple[int, ...] = (3, 6, 12, 24, 48, 96)

# Rich pool of distinct emojis so every FunPay lot gets a unique eye-catching emoji.
EMOJI_POOL: tuple[str, ...] = (
    "🔥", "⚡", "💎", "🎮", "🚀", "👑", "🎯", "💥", "🌟", "✨",
    "🎲", "👾", "🍀", "🦊", "🐉", "🦄", "🐺", "🦁", "🐯", "🐼",
    "🐸", "🐙", "🦈", "🐳", "🌈", "🌙", "☄️", "❄️", "🍕", "🍒",
    "🍓", "🍉", "🍭", "🍩", "🧩", "🎰", "🎳", "🎨", "🎧", "🎸",
    "🏆", "🥇", "⚔️", "🏹", "🔮", "🧿", "💣", "🧨", "🎉", "🎊",
    "💜", "💙", "💚", "🧡", "❤️", "🖤", "💫", "🌀", "🔱", "⚜️",
    "🪐", "🌋", "🍁", "🌸", "🌺", "🌻", "🌴", "🍄", "🐝", "🦋",
    "🐞", "🦂", "🦅", "🦉", "🐬", "🐋", "💀", "👻", "🤖", "👽",
    "🎃", "🧸", "🪁", "🎭", "🃏", "🀄", "🎴", "🧊", "🍹", "🍿",
    "🏁", "🚩", "💠", "🔷", "🔶", "🟣", "🟢", "🔵", "🟡", "🟠",
    "🔴", "⭐", "🌠", "🍬", "🦖", "🦕", "🐍", "🦔", "🌊", "🌞",
    "🪙", "💰", "💸", "🔑", "🧰", "⚙️", "🛸", "🦾", "🧠", "🪓",
    "🧬", "🌌", "🎇", "🎆", "🍇", "🥝", "🍋", "🐊", "🦍", "🦈",
    "🦚", "🦜", "🍏", "🍎", "🍊", "🍌", "🍍", "🥭", "🍑", "🫐",
    "🥑", "🌶️", "🍔", "🍟", "🌭", "🌮", "🌯", "🍣", "🍤", "🍰",
)

_RU_ONE_HOUR_RE = re.compile(r"(?<!\d)1\s*час(?:а|ов)?\b", re.IGNORECASE)
_RU_ONE_H_SHORT_RE = re.compile(r"(?<!\d)1\s*ч\.?(?=\s|$|[|,!)\]—–\-/:])", re.IGNORECASE)
_EN_ONE_HOUR_RE = re.compile(r"(?<!\d)1\s*hours?\b", re.IGNORECASE)
_EN_ONE_H_SHORT_RE = re.compile(r"(?<!\d)1\s*h\.?(?=\s|$|[|,!)\]—–\-/:])", re.IGNORECASE)


def format_hours_ru(hours: int) -> str:
    """Return Russian phrase with proper pluralization: 1 час, 3 часа, 6 часов, 24 часа, 48 часов, 96 часов."""
    n = abs(int(hours))
    mod100 = n % 100
    mod10 = n % 10
    if 11 <= mod100 <= 14:
        unit = "часов"
    elif mod10 == 1:
        unit = "час"
    elif 2 <= mod10 <= 4:
        unit = "часа"
    else:
        unit = "часов"
    return f"{n} {unit}"


def format_hours_en(hours: int) -> str:
    """Return English duration phrase: 1 hour, 3 hours, 48 hours, 96 hours."""
    n = abs(int(hours))
    return f"{n} hour" if n == 1 else f"{n} hours"


def format_price(value: float) -> str:
    """Format price cleanly without trailing .00."""
    rounded = round(float(value), 2)
    if rounded.is_integer():
        return str(int(rounded))
    return f"{rounded:.2f}"


@dataclass(frozen=True)
class MarkupRule:
    """Markup rule for a specific rental duration."""

    percent: float = 50.0
    fixed: float = 0.0


def calculate_selling_price(
    kosell_cost: float,
    markup: MarkupRule,
    *,
    min_profit: float = 5.0,
    round_step: float = 1.0,
    manual_multiplier: float = 1.0,
    funpay_fee_percent: float = 0.0,
) -> float:
    """Calculate selling price on FunPay from KOSell cost and markup settings."""
    cost = max(0.0, float(kosell_cost))
    mult = max(0.1, float(manual_multiplier))

    raw = cost * (1.0 + float(markup.percent) / 100.0) * mult + float(markup.fixed)
    floor_price = cost + max(0.0, float(min_profit))
    price = max(raw, floor_price)

    if 0.0 < funpay_fee_percent < 95.0:
        price = price / (1.0 - funpay_fee_percent / 100.0)

    step = float(round_step)
    if step > 0:
        price = math.ceil(price / step - 1e-9) * step

    price = round(price, 2)
    return max(1.0, price)


def render_lot_text(
    template: str,
    hours: int,
    *,
    game_name: str = "",
    price: float | None = None,
    emoji: str = "🔥",
    lang: str = "ru",
    ensure_duration: bool = False,
) -> str:
    """Substitute game name, duration, price, and unique emoji into a FunPay lot title or description.

    Supports placeholders ({game}, {hours}, {hours_text}, {hours_ru}, {hours_en}, {price}, {emoji})
    and automatic replacement of '1 час' / '1ч' / '1 hour' from a 1-hour base lot.
    """
    if not template:
        return ""

    hours_ru = format_hours_ru(hours)
    hours_en = format_hours_en(hours)
    hours_text = hours_ru if lang == "ru" else hours_en

    has_placeholder = any(
        token in template
        for token in ("{hours}", "{hours_text}", "{hours_ru}", "{hours_en}")
    )

    result = template
    replacements = {
        "{hours}": str(hours),
        "{hours_text}": hours_text,
        "{hours_ru}": hours_ru,
        "{hours_en}": hours_en,
        "{game}": game_name,
        "{price}": format_price(price) if price is not None else "",
        "{emoji}": emoji or "🔥",
    }
    for token, val in replacements.items():
        if token in result:
            result = result.replace(token, val)

    replaced_implicit = False
    if not has_placeholder:
        if lang == "ru":
            new_res, count1 = _RU_ONE_HOUR_RE.subn(hours_ru, result)
            new_res, count2 = _RU_ONE_H_SHORT_RE.subn(f"{hours} ч", new_res)
            result = new_res
            replaced_implicit = (count1 + count2) > 0
        else:
            new_res, count1 = _EN_ONE_HOUR_RE.subn(hours_en, result)
            new_res, count2 = _EN_ONE_H_SHORT_RE.subn(f"{hours}h", new_res)
            result = new_res
            replaced_implicit = (count1 + count2) > 0

    if ensure_duration and not has_placeholder and not replaced_implicit:
        suffix = f" | {hours_text}"
        if hours_text.lower() not in result.lower():
            result = f"{result.rstrip()}{suffix}"

    return result
