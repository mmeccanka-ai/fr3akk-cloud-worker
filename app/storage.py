"""SQLite persistent storage for lot mappings, rentals, balance alerts, and chat history."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class ManagedLotRecord:
    base_lot_id: int
    hours: int
    funpay_lot_id: int
    kosell_product_id: int
    subcategory_id: int
    rendered_title_ru: str
    rendered_title_en: str
    last_price: float | None
    last_active: bool
    disabled_by_balance: bool
    disabled_by_stock: bool
    updated_at: float


@dataclass
class RentalOrderRecord:
    funpay_order_id: str
    funpay_chat_id: str
    buyer_username: str
    funpay_lot_id: int
    kosell_product_id: int
    game_name: str
    duration_hours: int
    rental_uid: str
    rental_number: str
    steam_login: str
    cost_paid: float
    sale_price: float
    currency: str
    status: str
    expires_at: str
    created_at: float
    subcategory_id: int = 0
    warned_15m: bool = False
    awaiting_extend: bool = False
    extend_lot_id: int = 0
    finished_notified: bool = False


class BotStorage:
    """Thread-safe SQLite database for bot state."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(
                """
                PRAGMA journal_mode=WAL;

                CREATE TABLE IF NOT EXISTS lot_groups (
                    base_lot_id INTEGER PRIMARY KEY,
                    kosell_product_id INTEGER NOT NULL,
                    game_name TEXT NOT NULL DEFAULT '',
                    subcategory_id INTEGER NOT NULL DEFAULT 0,
                    base_title_ru TEXT NOT NULL DEFAULT '',
                    base_title_en TEXT NOT NULL DEFAULT '',
                    base_desc_ru TEXT NOT NULL DEFAULT '',
                    base_desc_en TEXT NOT NULL DEFAULT '',
                    base_content_hash TEXT NOT NULL DEFAULT '',
                    last_bot_base_price REAL,
                    manual_price_multiplier REAL NOT NULL DEFAULT 1.0,
                    updated_at REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS managed_lots (
                    base_lot_id INTEGER NOT NULL,
                    hours INTEGER NOT NULL,
                    funpay_lot_id INTEGER NOT NULL,
                    kosell_product_id INTEGER NOT NULL,
                    subcategory_id INTEGER NOT NULL DEFAULT 0,
                    rendered_title_ru TEXT NOT NULL DEFAULT '',
                    rendered_title_en TEXT NOT NULL DEFAULT '',
                    last_price REAL,
                    last_active INTEGER NOT NULL DEFAULT 1,
                    disabled_by_balance INTEGER NOT NULL DEFAULT 0,
                    disabled_by_stock INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (base_lot_id, hours)
                );

                CREATE INDEX IF NOT EXISTS idx_managed_lots_fp_id
                    ON managed_lots (funpay_lot_id);

                CREATE TABLE IF NOT EXISTS rental_orders (
                    funpay_order_id TEXT PRIMARY KEY,
                    funpay_chat_id TEXT NOT NULL,
                    buyer_username TEXT NOT NULL DEFAULT '',
                    funpay_lot_id INTEGER NOT NULL DEFAULT 0,
                    kosell_product_id INTEGER NOT NULL DEFAULT 0,
                    game_name TEXT NOT NULL DEFAULT '',
                    duration_hours INTEGER NOT NULL DEFAULT 1,
                    rental_uid TEXT NOT NULL DEFAULT '',
                    rental_number TEXT NOT NULL DEFAULT '',
                    steam_login TEXT NOT NULL DEFAULT '',
                    cost_paid REAL NOT NULL DEFAULT 0,
                    sale_price REAL NOT NULL DEFAULT 0,
                    currency TEXT NOT NULL DEFAULT 'RUB',
                    status TEXT NOT NULL DEFAULT 'pending',
                    expires_at TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    subcategory_id INTEGER NOT NULL DEFAULT 0,
                    warned_15m INTEGER NOT NULL DEFAULT 0,
                    awaiting_extend INTEGER NOT NULL DEFAULT 0,
                    extend_lot_id INTEGER NOT NULL DEFAULT 0,
                    finished_notified INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_rental_orders_chat
                    ON rental_orders (funpay_chat_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS order_events (
                    funpay_order_id TEXT NOT NULL,
                    event_kind TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (funpay_order_id, event_kind)
                );

                CREATE TABLE IF NOT EXISTS kv_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ai_chat_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_ai_chat_history_chat
                    ON ai_chat_history (chat_id, id DESC);
                """
            )
            # Seamless schema migration for existing bot_state.db files
            existing_cols = {
                r["name"]
                for r in cur.execute("PRAGMA table_info(rental_orders)").fetchall()
            }
            migrations = [
                ("subcategory_id", "INTEGER NOT NULL DEFAULT 0"),
                ("warned_15m", "INTEGER NOT NULL DEFAULT 0"),
                ("awaiting_extend", "INTEGER NOT NULL DEFAULT 0"),
                ("extend_lot_id", "INTEGER NOT NULL DEFAULT 0"),
                ("finished_notified", "INTEGER NOT NULL DEFAULT 0"),
            ]
            for col_name, col_def in migrations:
                if col_name not in existing_cols:
                    cur.execute(f"ALTER TABLE rental_orders ADD COLUMN {col_name} {col_def}")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------- Key-Value State ----------

    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM kv_state WHERE key = ?", (key,)
            ).fetchone()
            if not row:
                return default
            return json.loads(row["value"])

    def set_kv(self, key: str, value: Any) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO kv_state (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value, ensure_ascii=False)),
            )
            self._conn.commit()

    def get_or_assign_lot_emoji(
        self, lot_key: str, pool: tuple[str, ...]
    ) -> str:
        """Return a stable unique emoji for (group_key, hours), rotating cleanly across the pool."""
        with self._lock:
            mapping: dict[str, str] = self.get_kv("lot_emojis", {})
            if lot_key in mapping:
                return mapping[lot_key]
            cursor = int(self.get_kv("lot_emoji_cursor", 0))
            emoji = pool[cursor % len(pool)]
            mapping[lot_key] = emoji
            self.set_kv("lot_emojis", mapping)
            self.set_kv("lot_emoji_cursor", cursor + 1)
            return emoji

    # ---------- Lot Groups & Managed Lots ----------

    def get_lot_group(self, base_lot_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM lot_groups WHERE base_lot_id = ?", (base_lot_id,)
            ).fetchone()
            return dict(row) if row else None

    def upsert_lot_group(
        self,
        *,
        base_lot_id: int,
        kosell_product_id: int,
        game_name: str,
        subcategory_id: int,
        base_title_ru: str,
        base_title_en: str,
        base_desc_ru: str,
        base_desc_en: str,
        base_content_hash: str,
        last_bot_base_price: float | None,
        manual_price_multiplier: float = 1.0,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO lot_groups (
                    base_lot_id, kosell_product_id, game_name, subcategory_id,
                    base_title_ru, base_title_en, base_desc_ru, base_desc_en,
                    base_content_hash, last_bot_base_price, manual_price_multiplier, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(base_lot_id) DO UPDATE SET
                    kosell_product_id = excluded.kosell_product_id,
                    game_name = excluded.game_name,
                    subcategory_id = excluded.subcategory_id,
                    base_title_ru = excluded.base_title_ru,
                    base_title_en = excluded.base_title_en,
                    base_desc_ru = excluded.base_desc_ru,
                    base_desc_en = excluded.base_desc_en,
                    base_content_hash = excluded.base_content_hash,
                    last_bot_base_price = excluded.last_bot_base_price,
                    manual_price_multiplier = excluded.manual_price_multiplier,
                    updated_at = excluded.updated_at
                """,
                (
                    base_lot_id,
                    kosell_product_id,
                    game_name,
                    subcategory_id,
                    base_title_ru,
                    base_title_en,
                    base_desc_ru,
                    base_desc_en,
                    base_content_hash,
                    last_bot_base_price,
                    manual_price_multiplier,
                    time.time(),
                ),
            )
            self._conn.commit()

    def upsert_managed_lot(
        self,
        *,
        base_lot_id: int,
        hours: int,
        funpay_lot_id: int,
        kosell_product_id: int,
        subcategory_id: int = 0,
        rendered_title_ru: str = "",
        rendered_title_en: str = "",
        last_price: float | None,
        last_active: bool,
        disabled_by_balance: bool = False,
        disabled_by_stock: bool = False,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO managed_lots (
                    base_lot_id, hours, funpay_lot_id, kosell_product_id,
                    subcategory_id, rendered_title_ru, rendered_title_en,
                    last_price, last_active, disabled_by_balance, disabled_by_stock, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(base_lot_id, hours) DO UPDATE SET
                    funpay_lot_id = excluded.funpay_lot_id,
                    kosell_product_id = excluded.kosell_product_id,
                    subcategory_id = excluded.subcategory_id,
                    rendered_title_ru = excluded.rendered_title_ru,
                    rendered_title_en = excluded.rendered_title_en,
                    last_price = excluded.last_price,
                    last_active = excluded.last_active,
                    disabled_by_balance = excluded.disabled_by_balance,
                    disabled_by_stock = excluded.disabled_by_stock,
                    updated_at = excluded.updated_at
                """,
                (
                    base_lot_id,
                    hours,
                    funpay_lot_id,
                    kosell_product_id,
                    subcategory_id,
                    rendered_title_ru,
                    rendered_title_en,
                    last_price,
                    int(last_active),
                    int(disabled_by_balance),
                    int(disabled_by_stock),
                    time.time(),
                ),
            )
            self._conn.commit()

    def _row_to_lot(self, row: sqlite3.Row) -> ManagedLotRecord:
        return ManagedLotRecord(
            base_lot_id=row["base_lot_id"],
            hours=row["hours"],
            funpay_lot_id=row["funpay_lot_id"],
            kosell_product_id=row["kosell_product_id"],
            subcategory_id=row["subcategory_id"],
            rendered_title_ru=row["rendered_title_ru"],
            rendered_title_en=row["rendered_title_en"],
            last_price=row["last_price"],
            last_active=bool(row["last_active"]),
            disabled_by_balance=bool(row["disabled_by_balance"]),
            disabled_by_stock=bool(row["disabled_by_stock"]),
            updated_at=row["updated_at"],
        )

    def get_managed_lots_for_base(self, base_lot_id: int) -> dict[int, ManagedLotRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM managed_lots WHERE base_lot_id = ? ORDER BY hours ASC",
                (base_lot_id,),
            ).fetchall()
            return {r["hours"]: self._row_to_lot(r) for r in rows}

    def get_all_managed_lots(self) -> list[ManagedLotRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM managed_lots ORDER BY base_lot_id ASC, hours ASC"
            ).fetchall()
            return [self._row_to_lot(r) for r in rows]

    def find_managed_lot_by_funpay_id(self, funpay_lot_id: int) -> ManagedLotRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM managed_lots WHERE funpay_lot_id = ?", (funpay_lot_id,)
            ).fetchone()
            return self._row_to_lot(row) if row else None

    def delete_managed_lot(self, base_lot_id: int, hours: int) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM managed_lots WHERE base_lot_id = ? AND hours = ?",
                (base_lot_id, hours),
            )
            self._conn.commit()

    # ---------- Rental Orders ----------

    def _row_to_order(self, row: sqlite3.Row) -> RentalOrderRecord:
        keys = row.keys()
        return RentalOrderRecord(
            funpay_order_id=row["funpay_order_id"],
            funpay_chat_id=row["funpay_chat_id"],
            buyer_username=row["buyer_username"],
            funpay_lot_id=row["funpay_lot_id"],
            kosell_product_id=row["kosell_product_id"],
            game_name=row["game_name"],
            duration_hours=row["duration_hours"],
            rental_uid=row["rental_uid"],
            rental_number=row["rental_number"],
            steam_login=row["steam_login"],
            cost_paid=row["cost_paid"],
            sale_price=row["sale_price"],
            currency=row["currency"],
            status=row["status"],
            expires_at=row["expires_at"],
            created_at=row["created_at"],
            subcategory_id=int(row["subcategory_id"]) if "subcategory_id" in keys else 0,
            warned_15m=bool(row["warned_15m"]) if "warned_15m" in keys else False,
            awaiting_extend=bool(row["awaiting_extend"]) if "awaiting_extend" in keys else False,
            extend_lot_id=int(row["extend_lot_id"]) if "extend_lot_id" in keys else 0,
            finished_notified=bool(row["finished_notified"]) if "finished_notified" in keys else False,
        )

    def get_order(self, funpay_order_id: str) -> RentalOrderRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM rental_orders WHERE funpay_order_id = ?",
                (funpay_order_id,),
            ).fetchone()
            return self._row_to_order(row) if row else None

    def save_order(self, record: RentalOrderRecord) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO rental_orders (
                    funpay_order_id, funpay_chat_id, buyer_username, funpay_lot_id,
                    kosell_product_id, game_name, duration_hours, rental_uid,
                    rental_number, steam_login, cost_paid, sale_price, currency,
                    status, expires_at, created_at,
                    subcategory_id, warned_15m, awaiting_extend, extend_lot_id, finished_notified
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(funpay_order_id) DO UPDATE SET
                    funpay_chat_id = excluded.funpay_chat_id,
                    buyer_username = excluded.buyer_username,
                    funpay_lot_id = excluded.funpay_lot_id,
                    kosell_product_id = excluded.kosell_product_id,
                    game_name = excluded.game_name,
                    duration_hours = excluded.duration_hours,
                    rental_uid = excluded.rental_uid,
                    rental_number = excluded.rental_number,
                    steam_login = excluded.steam_login,
                    cost_paid = excluded.cost_paid,
                    sale_price = excluded.sale_price,
                    currency = excluded.currency,
                    status = excluded.status,
                    expires_at = excluded.expires_at,
                    subcategory_id = excluded.subcategory_id,
                    warned_15m = excluded.warned_15m,
                    awaiting_extend = excluded.awaiting_extend,
                    extend_lot_id = excluded.extend_lot_id,
                    finished_notified = excluded.finished_notified
                """,
                (
                    record.funpay_order_id,
                    record.funpay_chat_id,
                    record.buyer_username,
                    record.funpay_lot_id,
                    record.kosell_product_id,
                    record.game_name,
                    record.duration_hours,
                    record.rental_uid,
                    record.rental_number,
                    record.steam_login,
                    record.cost_paid,
                    record.sale_price,
                    record.currency,
                    record.status,
                    record.expires_at,
                    record.created_at,
                    record.subcategory_id,
                    int(record.warned_15m),
                    int(record.awaiting_extend),
                    record.extend_lot_id,
                    int(record.finished_notified),
                ),
            )
            self._conn.commit()

    def get_latest_order_for_chat(
        self, funpay_chat_id: str, *, buyer_username: str = ""
    ) -> RentalOrderRecord | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT * FROM rental_orders
                WHERE funpay_chat_id = ? AND status = 'delivered' AND rental_uid != ''
                ORDER BY created_at DESC LIMIT 1
                """,
                (str(funpay_chat_id),),
            ).fetchone()
            if row:
                return self._row_to_order(row)
            if buyer_username:
                row = self._conn.execute(
                    """
                    SELECT * FROM rental_orders
                    WHERE LOWER(buyer_username) = LOWER(?) AND status = 'delivered' AND rental_uid != ''
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (buyer_username.strip(),),
                ).fetchone()
                if row:
                    return self._row_to_order(row)
            return None

    def get_unnotified_delivered_rentals(self) -> list[RentalOrderRecord]:
        """Return delivered rentals that haven't finished their expiry notification cycle yet."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM rental_orders
                WHERE status = 'delivered' AND rental_uid != '' AND finished_notified = 0
                ORDER BY created_at DESC
                """
            ).fetchall()
            return [self._row_to_order(r) for r in rows]

    def get_recent_orders(self, limit: int = 10) -> list[RentalOrderRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM rental_orders ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [self._row_to_order(r) for r in rows]

    def get_stats(self) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS total_orders,
                    SUM(CASE WHEN status IN ('delivered', 'extended') THEN 1 ELSE 0 END) AS delivered_orders,
                    COALESCE(SUM(CASE WHEN status IN ('delivered', 'extended') THEN sale_price ELSE 0 END), 0) AS total_revenue,
                    COALESCE(SUM(CASE WHEN status IN ('delivered', 'extended') THEN cost_paid ELSE 0 END), 0) AS total_cost
                FROM rental_orders
                """
            ).fetchone()
            lots_count = self._conn.execute(
                "SELECT COUNT(*) AS c, SUM(last_active) AS a FROM managed_lots"
            ).fetchone()
            revenue = float(row["total_revenue"] or 0.0)
            cost = float(row["total_cost"] or 0.0)
            return {
                "total_orders": int(row["total_orders"] or 0),
                "delivered_orders": int(row["delivered_orders"] or 0),
                "total_revenue": round(revenue, 2),
                "total_cost": round(cost, 2),
                "total_profit": round(revenue - cost, 2),
                "managed_lots": int(lots_count["c"] or 0),
                "active_lots": int(lots_count["a"] or 0),
            }

    # ---------- AI Chat History ----------

    def append_chat_message(self, chat_id: str, role: str, content: str, max_keep: int = 20) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO ai_chat_history (chat_id, role, content, created_at) VALUES (?, ?, ?, ?)",
                (str(chat_id), role, content, time.time()),
            )
            self._conn.execute(
                """
                DELETE FROM ai_chat_history
                WHERE chat_id = ? AND id NOT IN (
                    SELECT id FROM ai_chat_history WHERE chat_id = ? ORDER BY id DESC LIMIT ?
                )
                """,
                (str(chat_id), str(chat_id), max_keep),
            )
            self._conn.commit()

    def get_chat_history(self, chat_id: str, limit: int = 8) -> list[dict[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT role, content FROM ai_chat_history
                WHERE chat_id = ? ORDER BY id DESC LIMIT ?
                """,
                (str(chat_id), limit),
            ).fetchall()
            return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]

    # ---------- Once-Per-Order Event Deduplication ----------

    def has_order_event(self, funpay_order_id: str, event_kind: str) -> bool:
        clean_id = funpay_order_id.lstrip("#").strip()
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM order_events WHERE funpay_order_id = ? AND event_kind = ?",
                (clean_id, event_kind),
            ).fetchone()
            return row is not None

    def try_claim_order_event(self, funpay_order_id: str, event_kind: str) -> bool:
        """Atomically record (order_id, event_kind) once; return True only on the first call."""
        clean_id = funpay_order_id.lstrip("#").strip()
        if not clean_id:
            return False
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO order_events (funpay_order_id, event_kind, created_at) VALUES (?, ?, ?)",
                (clean_id, event_kind, time.time()),
            )
            self._conn.commit()
            return (cur.rowcount or 0) > 0
