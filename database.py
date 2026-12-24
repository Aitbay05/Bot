"""SQLite storage for Help Counter Bot.

Migration is additive: the existing orders/pending_orders/dispatchers data is kept.
A manual decrease in Google Sheets cancels the newest active order rows instead
of physically deleting them. Historical counts which do not have matching rows
are preserved as a per-employee baseline.
"""
from __future__ import annotations

import json
import logging
import uuid
from typing import Any, Dict, List, Optional

import aiosqlite

from config import DATABASE_PATH

logger = logging.getLogger(__name__)

_CREATE_ORDERS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS orders (
    order_number TEXT PRIMARY KEY,
    employee_name TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

_CREATE_PENDING_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS pending_orders (
    order_number TEXT PRIMARY KEY,
    employee_name TEXT NOT NULL,
    employee_chat_id INTEGER NOT NULL,
    package_count INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL
);
"""

_CREATE_DISPATCHERS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS dispatchers (
    chat_id INTEGER PRIMARY KEY,
    added_at TEXT NOT NULL
);
"""

_CREATE_SHEET_STATE_SQL = """
CREATE TABLE IF NOT EXISTS employee_sheet_state (
    employee_key TEXT PRIMARY KEY,
    employee_name TEXT NOT NULL,
    baseline_count INTEGER NOT NULL DEFAULT 0,
    last_sheet_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
"""

_CREATE_ADJUSTMENTS_SQL = """
CREATE TABLE IF NOT EXISTS order_adjustments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_name TEXT NOT NULL,
    previous_count INTEGER NOT NULL,
    requested_count INTEGER NOT NULL,
    cancelled_order_numbers TEXT NOT NULL DEFAULT '[]',
    baseline_delta INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
"""


def _employee_key(name: str) -> str:
    return " ".join((name or "").split()).casefold()


async def _table_columns(db: aiosqlite.Connection, table: str) -> set[str]:
    cursor = await db.execute(f"PRAGMA table_info({table})")
    return {row[1] for row in await cursor.fetchall()}


async def init_db() -> None:
    """Create tables and safely add columns to an existing installation."""
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("PRAGMA journal_mode=WAL;")
        await db.execute("PRAGMA foreign_keys=ON;")
        await db.execute(_CREATE_ORDERS_TABLE_SQL)
        await db.execute(_CREATE_PENDING_TABLE_SQL)
        await db.execute(_CREATE_DISPATCHERS_TABLE_SQL)

        order_columns = await _table_columns(db, "orders")
        migrations = (
            ("record_id", "ALTER TABLE orders ADD COLUMN record_id TEXT"),
            ("status", "ALTER TABLE orders ADD COLUMN status TEXT NOT NULL DEFAULT 'active'"),
            ("cancelled_at", "ALTER TABLE orders ADD COLUMN cancelled_at TEXT"),
            ("cancellation_reason", "ALTER TABLE orders ADD COLUMN cancellation_reason TEXT"),
        )
        for column, sql in migrations:
            if column not in order_columns:
                await db.execute(sql)

        # Stable IDs for rows created by the previous bot version.
        cursor = await db.execute(
            "SELECT order_number FROM orders WHERE record_id IS NULL OR record_id = ''"
        )
        for (order_number,) in await cursor.fetchall():
            record_id = uuid.uuid5(uuid.NAMESPACE_URL, f"help-counter-order:{order_number}").hex
            await db.execute(
                "UPDATE orders SET record_id = ? WHERE order_number = ?",
                (record_id, order_number),
            )

        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_record_id ON orders(record_id)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_orders_employee_status ON orders(employee_name, status)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_orders_created_at ON orders(created_at)"
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_pending_orders_status ON pending_orders(status)"
        )
        await db.execute(_CREATE_SHEET_STATE_SQL)
        await db.execute(_CREATE_ADJUSTMENTS_SQL)
        # Қолмен қосылған (нөмірсіз) +1-дердің реті: қай заказдан кейін қосылды.
        await db.execute(
            """CREATE TABLE IF NOT EXISTS manual_adds (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   employee_key TEXT NOT NULL,
                   after_rowid INTEGER NOT NULL)"""
        )
        await db.commit()
    logger.info("SQLite дерекқоры дайын және миграцияланды: %s", DATABASE_PATH)


class DuplicateOrderError(Exception):
    """Raised if an order number already exists in the active-order history."""


# ---------------------------------------------------------------------------
# Accepted orders and audit history
# ---------------------------------------------------------------------------

async def order_exists(order_number: str) -> bool:
    """Return True only when this order currently has an active registration.

    Cancelled rows remain in SQLite for audit history, but they must not block
    the same order from being registered again after it was returned.
    """
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cursor = await db.execute(
            """SELECT 1 FROM orders
               WHERE order_number = ? AND status = 'active'
               LIMIT 1""",
            (order_number,),
        )
        return await cursor.fetchone() is not None


async def save_order(order_number: str, employee_name: str, timestamp: str) -> str:
    """Register an order, or reactivate its cancelled row without losing history.

    The transaction prevents two simultaneous submissions from both accepting
    the same order. A reactivated row keeps its stable record_id.
    """
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute(
            "SELECT record_id, status FROM orders WHERE order_number = ?",
            (order_number,),
        )
        existing = await cursor.fetchone()

        if existing is not None:
            record_id, status = existing
            if status == "active":
                await db.rollback()
                logger.warning("Белсенді заказ қайталап тіркелмек болды: %s", order_number)
                raise DuplicateOrderError(order_number)

            if not record_id:
                record_id = uuid.uuid5(
                    uuid.NAMESPACE_URL, f"help-counter-order:{order_number}"
                ).hex

            await db.execute(
                """UPDATE orders
                   SET record_id = ?, employee_name = ?, created_at = ?,
                       status = 'active', cancelled_at = NULL,
                       cancellation_reason = NULL
                   WHERE order_number = ? AND status != 'active'""",
                (record_id, employee_name, timestamp, order_number),
            )
        else:
            record_id = uuid.uuid4().hex
            await db.execute(
                """INSERT INTO orders
                   (order_number, record_id, employee_name, created_at, status)
                   VALUES (?, ?, ?, ?, 'active')""",
                (order_number, record_id, employee_name, timestamp),
            )

        await db.commit()

    logger.info(
        "Заказ тіркелді/қайта белсендірілді: %s (%s), record_id=%s",
        order_number, employee_name, record_id,
    )
    return record_id


async def get_active_order_count(employee_name: str) -> int:
    key = _employee_key(employee_name)
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT employee_name, status FROM orders WHERE status = 'active'"
        )
        rows = await cursor.fetchall()
    return sum(1 for row in rows if _employee_key(row["employee_name"]) == key)


async def get_employee_display_count(employee_name: str) -> Optional[int]:
    """Return baseline + active DB orders; None means sheet state is not initialized yet."""
    key = _employee_key(employee_name)
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cursor = await db.execute(
            "SELECT baseline_count FROM employee_sheet_state WHERE employee_key = ?",
            (key,),
        )
        state = await cursor.fetchone()
        if state is None:
            return None
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT employee_name FROM orders WHERE status = 'active'")
        rows = await cursor.fetchall()
    active_count = sum(1 for row in rows if _employee_key(row["employee_name"]) == key)
    return int(state[0]) + active_count


async def mark_employee_sheet_count_synced(
    employee_name: str, sheet_count: int, timestamp: str
) -> None:
    """Record a successful bot-to-Sheets write without changing the legacy baseline."""
    key = _employee_key(employee_name)
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute(
            "SELECT baseline_count FROM employee_sheet_state WHERE employee_key = ?", (key,)
        )
        state = await cursor.fetchone()
        if state is None:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT employee_name FROM orders WHERE status = 'active'")
            rows = await cursor.fetchall()
            active_count = sum(
                1 for row in rows if _employee_key(row["employee_name"]) == key
            )
            baseline = max(0, int(sheet_count) - active_count)
            await db.execute(
                """INSERT INTO employee_sheet_state
                   (employee_key, employee_name, baseline_count, last_sheet_count, updated_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (key, employee_name, baseline, int(sheet_count), timestamp),
            )
        else:
            await db.execute(
                """UPDATE employee_sheet_state
                   SET employee_name = ?, last_sheet_count = ?, updated_at = ?
                   WHERE employee_key = ?""",
                (employee_name, int(sheet_count), timestamp, key),
            )
        await db.commit()


async def apply_sheet_count_change(
    employee_name: str, sheet_count: int, timestamp: str
) -> Dict[str, Any]:
    """Apply an edited Sheets count to the DB and cancel newest active orders.

    The first read establishes a legacy baseline so a pre-existing sheet count
    is not mistakenly treated as a new order or deleted history. Later decreases
    cancel newest active DB rows first. If the decrease exceeds available order
    rows, the remaining difference is deducted from the legacy baseline.
    Manual increases are kept as baseline adjustments, not fake order records.
    """
    if isinstance(sheet_count, bool) or not isinstance(sheet_count, int) or sheet_count < 0:
        raise ValueError("Количество помощи должно быть целым числом не меньше 0")

    key = _employee_key(employee_name)
    cancelled: List[Dict[str, Any]] = []
    manual_change = False
    previous_count = sheet_count
    baseline_delta = 0
    manual_removed = 0

    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cursor = await db.execute(
            "SELECT * FROM employee_sheet_state WHERE employee_key = ?", (key,)
        )
        state = await cursor.fetchone()

        cursor = await db.execute(
            "SELECT rowid AS _rowid, * FROM orders WHERE status = 'active'"
        )
        all_active = await cursor.fetchall()
        employee_active = [
            dict(row) for row in all_active
            if _employee_key(row["employee_name"]) == key
        ]

        if state is None:
            baseline = max(0, sheet_count - len(employee_active))
            await db.execute(
                """INSERT INTO employee_sheet_state
                   (employee_key, employee_name, baseline_count, last_sheet_count, updated_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (key, employee_name, baseline, sheet_count, timestamp),
            )
            expected_count = baseline + len(employee_active)
            await db.commit()
            return {
                "name": employee_name,
                "count": expected_count,
                "cancelled_orders": [],
                "initialized": True,
                "changed": False,
            }

        previous_count = int(state["last_sheet_count"])
        baseline = int(state["baseline_count"])
        if sheet_count != previous_count:
            manual_change = True
            if sheet_count < previous_count:
                decrease = previous_count - sheet_count
                # Ең соңғы қосылғаны бірінші алынады: заказ да, нөмірсіз +1 де.
                cursor = await db.execute(
                    "SELECT id, after_rowid FROM manual_adds WHERE employee_key = ?", (key,)
                )
                entries = [((row["_rowid"], 0, 0), row) for row in employee_active]
                entries += [
                    ((row["after_rowid"], 1, row["id"]), row["id"])
                    for row in await cursor.fetchall()
                ]
                entries.sort(key=lambda entry: entry[0], reverse=True)

                to_cancel = []
                for (_, is_manual, _), item in entries[:decrease]:
                    if is_manual:
                        await db.execute("DELETE FROM manual_adds WHERE id = ?", (item,))
                        manual_removed += 1
                        continue
                    # Заказ базадан толық өшіріледі, сондықтан қайта жіберуге болады.
                    for table in ("orders", "pending_orders"):
                        await db.execute(
                            f"DELETE FROM {table} WHERE order_number = ?",
                            (item["order_number"],),
                        )
                    to_cancel.append(item)
                    cancelled.append(item)
                baseline -= min(baseline, manual_removed)
                remaining = decrease - len(to_cancel)
                remaining -= manual_removed
                untracked = min(baseline, remaining)
                baseline -= untracked
                baseline_delta = -(manual_removed + untracked)
            else:
                # An increase cannot safely invent order numbers; keep it as an
                # explicit historical/manual baseline adjustment instead.
                baseline_delta = sheet_count - previous_count
                baseline += baseline_delta
                last_rowid = max((row["_rowid"] for row in employee_active), default=0)
                await db.executemany(
                    "INSERT INTO manual_adds (employee_key, after_rowid) VALUES (?, ?)",
                    [(key, last_rowid)] * baseline_delta,
                )

        active_after = len(employee_active) - len(cancelled)
        expected_count = max(0, baseline + active_after)
        await db.execute(
            """UPDATE employee_sheet_state
               SET employee_name = ?, baseline_count = ?, last_sheet_count = ?, updated_at = ?
               WHERE employee_key = ?""",
            (employee_name, baseline, sheet_count, timestamp, key),
        )

        if manual_change:
            await db.execute(
                """INSERT INTO order_adjustments
                   (employee_name, previous_count, requested_count,
                    cancelled_order_numbers, baseline_delta, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    employee_name,
                    previous_count,
                    sheet_count,
                    json.dumps([row["order_number"] for row in cancelled], ensure_ascii=False),
                    baseline_delta,
                    timestamp,
                ),
            )

        await db.commit()

    if cancelled:
        logger.warning(
            "Google Sheets арқылы %s қызметкерінің %s соңғы заказы қайтарылды: %s",
            employee_name,
            len(cancelled),
            ", ".join(row["order_number"] for row in cancelled),
        )
    elif manual_change:
        logger.info(
            "Google Sheets қолмен өзгертілді: %s, %s -> %s (baseline delta=%s)",
            employee_name, previous_count, sheet_count, baseline_delta,
        )

    return {
        "name": employee_name,
        "count": expected_count,
        "cancelled_orders": cancelled,
        "previous_count": previous_count,
        "manual_removed": manual_removed,
        "initialized": False,
        "changed": manual_change,
    }


async def get_all_orders() -> List[Dict[str, Any]]:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """SELECT record_id, order_number, employee_name, created_at,
                      status, cancelled_at, cancellation_reason
               FROM orders ORDER BY created_at, rowid"""
        )
        return [dict(row) for row in await cursor.fetchall()]


# ---------------------------------------------------------------------------
# Pending orders
# --------------------------------------------------------------------------------------

async def pending_order_exists(order_number: str) -> bool:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cursor = await db.execute(
            "SELECT 1 FROM pending_orders WHERE order_number = ? AND status = 'pending' LIMIT 1",
            (order_number,),
        )
        return await cursor.fetchone() is not None


async def save_pending_order(
    order_number: str,
    employee_name: str,
    employee_chat_id: int,
    package_count: Optional[int],
    timestamp: str,
) -> None:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cursor = await db.execute(
            """INSERT INTO pending_orders
               (order_number, employee_name, employee_chat_id, package_count, status, created_at)
               VALUES (?, ?, ?, ?, 'pending', ?)
               ON CONFLICT(order_number) DO UPDATE SET
                   employee_name = excluded.employee_name,
                   employee_chat_id = excluded.employee_chat_id,
                   package_count = excluded.package_count,
                   status = 'pending',
                   created_at = excluded.created_at
               WHERE pending_orders.status = 'rejected'
                  OR (
                      pending_orders.status = 'accepted'
                      AND EXISTS (
                          SELECT 1 FROM orders
                          WHERE orders.order_number = pending_orders.order_number
                            AND orders.status = 'cancelled'
                      )
                  )""",
            (order_number, employee_name, employee_chat_id, package_count, timestamp),
        )
        await db.commit()
        if cursor.rowcount == 0:
            raise DuplicateOrderError(order_number)
    logger.info("Тапсырыс диспетчерді күтуде: %s (%s)", order_number, employee_name)


async def get_pending_order(order_number: str) -> Optional[dict]:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM pending_orders WHERE order_number = ? LIMIT 1", (order_number,)
        )
        row = await cursor.fetchone()
        return dict(row) if row else None


async def get_all_pending_orders() -> List[dict]:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM pending_orders WHERE status = 'pending' ORDER BY created_at"
        )
        return [dict(row) for row in await cursor.fetchall()]


async def update_pending_order_status(order_number: str, status: str) -> bool:
    if status not in {"accepted", "rejected"}:
        raise ValueError("Pending order status must be 'accepted' or 'rejected'")
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cursor = await db.execute(
            "UPDATE pending_orders SET status = ? WHERE order_number = ? AND status = 'pending'",
            (status, order_number),
        )
        await db.commit()
        updated = cursor.rowcount > 0
    if updated:
        logger.info("Тапсырыс статусы жаңартылды: %s -> %s", order_number, status)
    return updated


async def restore_pending_order(order_number: str) -> None:
    """Return an accepted order to 'pending' when saving it failed."""
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute(
            "UPDATE pending_orders SET status = 'pending' "
            "WHERE order_number = ? AND status = 'accepted'",
            (order_number,),
        )
        await db.commit()


# ---------------------------------------------------------------------------
# Dispatchers
# ---------------------------------------------------------------------------

async def add_dispatcher(chat_id: int, timestamp: str) -> None:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO dispatchers (chat_id, added_at) VALUES (?, ?)",
            (chat_id, timestamp),
        )
        await db.commit()
    logger.info("Диспетчер қосылды: %s", chat_id)


async def get_dispatcher_chat_ids() -> List[int]:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cursor = await db.execute("SELECT chat_id FROM dispatchers")
        return [row[0] for row in await cursor.fetchall()]


async def is_dispatcher(chat_id: int) -> bool:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        cursor = await db.execute(
            "SELECT 1 FROM dispatchers WHERE chat_id = ? LIMIT 1", (chat_id,)
        )
        return await cursor.fetchone() is not None


async def remove_dispatcher(chat_id: int) -> None:
    async with aiosqlite.connect(DATABASE_PATH) as db:
        await db.execute("DELETE FROM dispatchers WHERE chat_id = ?", (chat_id,))
        await db.commit()
    logger.info("Диспетчер өшірілді: %s", chat_id)
