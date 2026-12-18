"""Matches KOSell game names to real FunPay categories and account/rental subcategories."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from funpay import Category, SubCategory, SubCategoryType

SubCategoryPreference = Literal["accounts", "rental", "offline"]

# Platform/store-level FunPay categories that should NOT be auto-matched as a specific game.
GENERIC_PLATFORM_CATEGORIES: frozenset[str] = frozenset(
    {
        "steam",
        "epic games",
        "origin",
        "ea app",
        "ubisoft",
        "ubisoft connect",
        "uplay",
        "playstation",
        "psn",
        "xbox",
        "nintendo",
        "battle net",
        "battlenet",
        "gog",
        "rockstar games",
        "vk play",
        "microsoft store",
        "social club",
        "прочее",
        "другие игры",
        "остальные игры",
    }
)

# Normalized KOSell name -> normalized FunPay category name overrides for well-known title mismatches.
GAME_ALIASES: dict[str, list[str]] = {
    "grand theft auto 5": ["gta 5 online", "gta 5", "grand theft auto 5"],
    "grand theft auto v": ["gta 5 online", "gta 5", "grand theft auto 5"],
    "gta 5": ["gta 5 online", "gta 5"],
    "gta v": ["gta 5 online", "gta 5"],
    "grand theft auto 6": ["gta 6"],
    "counter strike 2": ["counter strike 2", "cs 2", "cs2"],
    "cs2": ["counter strike 2"],
    "cs go": ["counter strike go", "counter strike 2"],
    "pubg battlegrounds": ["pubg", "pubg battlegrounds"],
    "playerunknowns battlegrounds": ["pubg"],
    "forza horizon 5": ["forza horizon", "forza horizon 5"],
    "forza horizon 4": ["forza horizon", "forza horizon 4"],
    "the witcher 3 wild hunt": ["the witcher 3", "witcher 3", "ведьмак 3"],
    "the witcher 3": ["the witcher 3", "witcher 3", "ведьмак 3"],
    "red dead redemption 2": ["red dead redemption 2", "rdr 2"],
    "god of war ragnarok": ["god of war ragnarok", "god of war"],
    "marvels spider man remastered": ["marvels spider man", "spider man", "человек паук"],
    "marvels spider man 2": ["marvels spider man 2", "spider man 2"],
    "ea sports fc 25": ["ea sports fc 25", "fc 25"],
    "ea sports fc 26": ["ea sports fc 26", "fc 26"],
    "ea sports fc 24": ["ea sports fc 24", "fc 24"],
    "call of duty modern warfare 3": ["call of duty modern warfare 3", "call of duty"],
    "call of duty black ops 6": ["call of duty black ops 6", "call of duty"],
    "tom clancys rainbow six siege": ["rainbow six siege", "tom clancys rainbow six siege"],
    "baldurs gate 3": ["baldurs gate 3", "baldur gate 3"],
    "hogwarts legacy": ["hogwarts legacy"],
    "the last of us part 1": ["the last of us", "the last of us part 1"],
    "the last of us part 2": ["the last of us part 2", "the last of us"],
    "ghost of tsushima": ["ghost of tsushima"],
    "sekiro shadows die twice": ["sekiro", "sekiro shadows die twice"],
    "dark souls 3": ["dark souls 3", "dark souls"],
    "elden ring": ["elden ring"],
    "cyberpunk 2077": ["cyberpunk 2077"],
    "stalker 2 heart of chornobyl": ["s t a l k e r 2", "stalker 2"],
    "black myth wukong": ["black myth wukong"],
    "kingdom come deliverance 2": ["kingdom come deliverance 2", "kingdom come deliverance"],
    "monster hunter wilds": ["monster hunter wilds", "monster hunter"],
    "helldivers 2": ["helldivers 2"],
    "palworld": ["palworld"],
    "dayz": ["dayz"],
    "rust": ["rust"],
    "escape from tarkov": ["escape from tarkov"],
    "dead by daylight": ["dead by daylight"],
    "beamng drive": ["beamng drive"],
    "euro truck simulator 2": ["euro truck simulator 2"],
    "assassins creed shadows": ["assassins creed shadows", "assassins creed"],
    "assassins creed mirage": ["assassins creed mirage", "assassins creed"],
    "assassins creed valhalla": ["assassins creed valhalla", "assassins creed"],
    "resident evil 4": ["resident evil 4"],
    "resident evil village": ["resident evil village"],
    "resident evil 2": ["resident evil 2", "resident evil"],
    "silent hill 2": ["silent hill 2", "silent hill"],
    "mortal kombat 1": ["mortal kombat 1", "mortal kombat"],
    "mortal kombat 11": ["mortal kombat 11", "mortal kombat"],
    "street fighter 6": ["street fighter 6"],
    "tekken 8": ["tekken 8"],
    "dying light 2 stay human": ["dying light 2", "dying light"],
    "detroit become human": ["detroit become human"],
    "it takes two": ["it takes two"],
    "split fiction": ["split fiction"],
    "atomic heart": ["atomic heart"],
    "horizon forbidden west": ["horizon forbidden west", "horizon"],
    "horizon zero dawn": ["horizon zero dawn", "horizon"],
    "days gone": ["days gone"],
    "uncharted legacy of thieves collection": ["uncharted"],
    "no mans sky": ["no mans sky"],
    "subnautica": ["subnautica"],
    "terraria": ["terraria"],
    "stardew valley": ["stardew valley"],
    "garrys mod": ["garrys mod"],
    "left 4 dead 2": ["left 4 dead 2"],
    "ark survival ascended": ["ark survival ascended", "ark"],
    "ark survival evolved": ["ark survival evolved", "ark"],
}

_EDITION_STRIP_RE = re.compile(
    r"\b(?:"
    r"definitive|complete|ultimate|deluxe|standard|digital|gold|platinum|collector'?s|"
    r"game of the year|goty|remastered|remake|director'?s cut|enhanced|anniversary|"
    r"legacy|edition|bundle|collection|pack|pc|steam|online|offline|"
    r"phantom liberty|shadow of the erdtree"
    r")\b",
    re.IGNORECASE,
)

_ROMAN_MAP = {
    "viii": "8",
    "vii": "7",
    "vi": "6",
    "iv": "4",
    "iii": "3",
    "ii": "2",
    "v": "5",
    "ix": "9",
    "x": "10",
}
_ROMAN_WORD_RE = re.compile(r"\b(viii|vii|vi|iv|iii|ii|ix|v|x)\b", re.IGNORECASE)
_NON_ALNUM_RE = re.compile(r"[^a-zа-яё0-9]+", re.IGNORECASE)
_NUM_RE = re.compile(r"\b\d+\b")
_YEAR_PARENS_RE = re.compile(r"\(\s*(?:19|20)\d{2}\s*\)")


def normalize_game_name(name: str, *, strip_editions: bool = False) -> str:
    """Normalize a game title for reliable cross-platform matching."""
    s = (name or "").lower()
    s = s.replace("™", "").replace("®", "").replace("©", "")
    s = s.replace("’", "'").replace("`", "'").replace("'", "")
    s = s.replace("&", " and ")
    s = _YEAR_PARENS_RE.sub(" ", s)
    if strip_editions:
        s = _EDITION_STRIP_RE.sub(" ", s)
    s = _NON_ALNUM_RE.sub(" ", s).strip()
    s = _ROMAN_WORD_RE.sub(lambda m: _ROMAN_MAP[m.group(1).lower()], s)
    return " ".join(s.split())


def _extract_numbers(normalized: str) -> set[str]:
    return set(_NUM_RE.findall(normalized))


def _common_subcategories(cat: Category) -> list[SubCategory]:
    return [s for s in cat.subcategories if s.type is SubCategoryType.COMMON]


def pick_best_subcategory(
    cat: Category,
    preference: SubCategoryPreference = "accounts",
) -> SubCategory | None:
    """Choose the best FunPay COMMON ('lots') subcategory for selling/renting a game account."""
    subs = _common_subcategories(cat)
    if not subs:
        return None

    if preference == "rental":
        priorities = [
            ("аренда аккаунт", 100),
            ("аренда", 95),
            ("аккаунты с игр", 85),
            ("аккаунт", 80),
            ("оффлайн активац", 60),
            ("офлайн активац", 60),
        ]
    elif preference == "offline":
        priorities = [
            ("оффлайн активац", 100),
            ("офлайн активац", 100),
            ("аккаунт", 80),
            ("аренда", 70),
        ]
    else:  # "accounts" (default: sell/rent game accounts)
        priorities = [
            ("аккаунты с игр", 100),
            ("аккаунты", 98),
            ("аккаунт", 92),
            ("аренда аккаунт", 86),
            ("аренда", 80),
            ("оффлайн активац", 60),
            ("офлайн активац", 60),
        ]

    best: tuple[int, SubCategory] | None = None
    for sub in subs:
        low = sub.name.strip().lower()
        score = 0
        for kw, pts in priorities:
            if low == kw:
                score = max(score, pts + 5)
            elif kw in low:
                score = max(score, pts)
        if score > 0 and (best is None or score > best[0]):
            best = (score, sub)

    return best[1] if best is not None else None


@dataclass(frozen=True)
class FunPayCategoryMatch:
    category: Category
    subcategory: SubCategory
    score: int


class FunPayCategoryIndex:
    """Fast normalized lookup index over FunPay's live categories."""

    def __init__(self, categories: list[Category]) -> None:
        self.categories = list(categories)
        self._by_exact: dict[str, list[Category]] = {}
        self._by_stripped: dict[str, list[Category]] = {}
        self._game_entries: list[tuple[Category, str, str, set[str]]] = []

        for cat in self.categories:
            exact = normalize_game_name(cat.name, strip_editions=False)
            stripped = normalize_game_name(cat.name, strip_editions=True)
            if not exact or exact in GENERIC_PLATFORM_CATEGORIES:
                continue
            if not _common_subcategories(cat):
                continue

            self._by_exact.setdefault(exact, []).append(cat)
            if stripped:
                self._by_stripped.setdefault(stripped, []).append(cat)
            self._game_entries.append((cat, exact, stripped, _extract_numbers(exact)))

    def match_game(
        self,
        kosell_game_name: str,
        preference: SubCategoryPreference = "accounts",
    ) -> FunPayCategoryMatch | None:
        """Match a KOSell game strictly to a real FunPay game category + account/rental subcategory.

        Returns None if the game does not have a matching FunPay category with an eligible subcategory.
        """
        exact = normalize_game_name(kosell_game_name, strip_editions=False)
        stripped = normalize_game_name(kosell_game_name, strip_editions=True)
        if not exact:
            return None

        # Also try base title before ':' (e.g. 'Cyberpunk 2077: Phantom Liberty' -> 'Cyberpunk 2077')
        colon_base = ""
        if ":" in kosell_game_name:
            colon_base = normalize_game_name(kosell_game_name.split(":", 1)[0], strip_editions=True)

        # 1. Direct exact / stripped / alias lookups
        candidate_keys: list[tuple[str, int]] = [(exact, 100)]
        if stripped and stripped != exact:
            candidate_keys.append((stripped, 96))
        for alias_src in (exact, stripped):
            for alias_target in GAME_ALIASES.get(alias_src, []):
                candidate_keys.append((alias_target, 97))
        if colon_base and len(colon_base) >= 4:
            candidate_keys.append((colon_base, 90))

        for key, score in candidate_keys:
            cats = self._by_exact.get(key) or self._by_stripped.get(key)
            if cats:
                for cat in cats:
                    sub = pick_best_subcategory(cat, preference)
                    if sub is not None:
                        return FunPayCategoryMatch(category=cat, subcategory=sub, score=score)

        # 2. Controlled token/prefix matching with strict sequel-number guard
        src_nums = _extract_numbers(exact)
        src_tokens = set((stripped or exact).split())
        if not src_tokens:
            return None

        best: FunPayCategoryMatch | None = None
        for cat, cat_exact, cat_stripped, cat_nums in self._game_entries:
            # Never cross-match different sequel numbers (e.g. GTA 5 vs GTA 6, RE 4 vs RE 2)
            if src_nums and cat_nums and src_nums != cat_nums:
                continue
            # Don't match a sequel against an unnumbered base unless via explicit alias or colon base
            if src_nums and not cat_nums and not (colon_base and colon_base == cat_exact):
                # Allow e.g. 'Forza Horizon 5' -> 'Forza Horizon' only when cat has >= 2 words and is exact prefix
                if not (len(cat_exact.split()) >= 2 and exact.startswith(cat_exact + " ")):
                    continue
            if cat_nums and not src_nums:
                continue

            sub = pick_best_subcategory(cat, preference)
            if sub is None:
                continue

            cat_tokens = set((cat_stripped or cat_exact).split())
            if not cat_tokens:
                continue

            # Reject ultra-short ambiguous single-word matches unless exact
            if len(cat_exact) < 4:
                continue

            # Exact prefix with word boundary (e.g. 'god of war ragnarok' vs 'god of war')
            score = 0
            if (stripped or exact) == (cat_stripped or cat_exact):
                score = 95
            elif (
                len(cat_tokens) >= 2
                and cat_tokens.issubset(src_tokens)
                and (stripped or exact).startswith(cat_stripped or cat_exact)
            ):
                score = 86
            elif (
                len(src_tokens) >= 2
                and src_tokens.issubset(cat_tokens)
                and (cat_stripped or cat_exact).startswith(stripped or exact)
            ):
                # e.g. 'GTA 5' vs 'GTA 5 Online'
                score = 84

            if score > 0 and (best is None or score > best.score):
                best = FunPayCategoryMatch(category=cat, subcategory=sub, score=score)

        return best


def serialize_categories_for_ui(categories: list[Category]) -> list[dict]:
    """Serialize FunPay categories with their COMMON ('lots') subcategories for UI dropdowns."""
    result: list[dict] = []
    for cat in sorted(categories, key=lambda c: c.name.lower()):
        subs = [
            {"id": s.id, "name": s.name}
            for s in _common_subcategories(cat)
        ]
        if not subs:
            continue
        result.append({"id": cat.id, "name": cat.name, "subcategories": subs})
    return result


# Reverse alias lookup: FunPay/colloquial alias -> list of normalized KOSell names.
_REVERSE_ALIASES: dict[str, list[str]] = {}
for _k_src, _fp_targets in GAME_ALIASES.items():
    for _fp_t in _fp_targets:
        _REVERSE_ALIASES.setdefault(_fp_t, []).append(_k_src)
    _REVERSE_ALIASES.setdefault(_k_src, []).append(_k_src)

_HOURS_RE = re.compile(
    r"(?<!\d)(\d{1,4})\s*(?:час(?:а|ов)?|ч\.?|hours?|hrs?|h\.?)(?=\s|$|[^\wа-яё])",
    re.IGNORECASE,
)
_DAYS_RE = re.compile(
    r"(?<!\d)(\d{1,3})\s*(?:дн(?:я|ей)|день|сут(?:ок|ки)?|days?|d\.?)(?=\s|$|[^\wа-яё])",
    re.IGNORECASE,
)
_SUTKI_RE = re.compile(r"(?<!\w)сутки(?=\s|$|[^\wа-яё])", re.IGNORECASE)


def extract_duration_hours_from_text(text: str) -> int | None:
    """Extract rental duration in hours from an order/lot title (supports hours and days)."""
    raw = text or ""
    m_h = _HOURS_RE.search(raw)
    if m_h:
        val = int(m_h.group(1))
        if 1 <= val <= 8760:
            return val
    m_d = _DAYS_RE.search(raw)
    if m_d:
        days = int(m_d.group(1))
        if 1 <= days <= 365:
            return days * 24
    if _SUTKI_RE.search(raw):
        return 24
    return None


def _contains_whole_phrase(haystack_padded: str, needle: str) -> bool:
    return bool(needle) and f" {needle} " in haystack_padded


def match_order_text_to_kosell_product(
    order_text: str,
    products: list,
    *,
    subcategory_name: str = "",
):
    """Match a FunPay order title (and optional subcategory name) directly to a KOSell product.

    Prefers exact/longest phrase matches found inside the order title, respects sequel numbers
    (so GTA 5 never buys GTA 6, Resident Evil 4 never buys Resident Evil 2), and understands
    common aliases (GTA 5 <-> Grand Theft Auto V, CS2 <-> Counter-Strike 2, Ведьмак 3, etc.).
    """
    title_norm = normalize_game_name(order_text, strip_editions=False)
    sub_norm = normalize_game_name(subcategory_name, strip_editions=False)
    combined_norm = f"{title_norm} {sub_norm}".strip()
    if not combined_norm:
        return None

    title_pad = f" {title_norm} "
    sub_pad = f" {sub_norm} "
    combined_pad = f" {combined_norm} "

    title_nums = _extract_numbers(title_norm)
    sub_nums = _extract_numbers(sub_norm)

    best: tuple[int, object] | None = None

    for prod in products:
        p_exact = normalize_game_name(prod.name, strip_editions=False)
        p_stripped = normalize_game_name(prod.name, strip_editions=True)
        if not p_exact:
            continue

        # Collect candidate phrases that identify this KOSell product
        phrases: list[tuple[str, int]] = [(p_exact, 100)]
        if p_stripped and p_stripped != p_exact and len(p_stripped) >= 4:
            phrases.append((p_stripped, 92))
        if ":" in prod.name:
            colon_base = normalize_game_name(prod.name.split(":", 1)[0], strip_editions=True)
            if len(colon_base) >= 4:
                phrases.append((colon_base, 86))

        # Add known aliases pointing to/from this KOSell game
        for src_key in (p_exact, p_stripped):
            for alias in GAME_ALIASES.get(src_key, []):
                if alias:
                    phrases.append((alias, 95))
            for rev_alias, targets in _REVERSE_ALIASES.items():
                if src_key in targets and rev_alias:
                    phrases.append((rev_alias, 94))

        p_nums = _extract_numbers(p_exact)

        # Evaluate best phrase match for this product
        prod_best_score = 0
        for phrase, base_pts in phrases:
            if len(phrase) < 3:
                continue

            # Guard sequel numbers if product itself has a specific sequel number (e.g. 2, 3, 4, 5, 6)
            # Exclude common rental durations (1, 3, 6, 12, 24, 48, 96) from interfering with title_nums check
            in_title = _contains_whole_phrase(title_pad, phrase)
            in_sub = _contains_whole_phrase(sub_pad, phrase)
            if not in_title and not in_sub:
                continue

            phrase_nums = _extract_numbers(phrase)
            # If the matched phrase doesn't include the product's sequel number, ensure no conflicting sequel is present
            if p_nums and not phrase_nums:
                check_nums = title_nums if in_title else sub_nums
                # Remove pure rental duration numbers from conflict check
                non_dur_nums = check_nums - {"1", "3", "6", "12", "24", "48", "96"}
                if non_dur_nums and not (p_nums & non_dur_nums):
                    continue

            score = base_pts + len(phrase) * 2
            if in_title:
                score += 40  # Title match beats subcategory-only match
            if prod.is_available:
                score += 5   # Slight tie-breaker toward in-stock product

            if score > prod_best_score:
                prod_best_score = score

        if prod_best_score > 0 and (best is None or prod_best_score > best[0]):
            best = (prod_best_score, prod)

    return best[1] if best is not None else None

