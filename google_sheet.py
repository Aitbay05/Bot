"""Google Sheets integration for Help Counter Bot.

The configured worksheet keeps its familiar two-column layout:
    A: ФИО
    B: Количество помощи

A second worksheet named ``Заказдар`` is created for an order ledger. Manual
changes to column B are polled by the bot (default every 60 seconds). A lower
number cancels the newest active SQLite orders; rows are not deleted.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Dict, List, Optional

import gspread
import requests
from google.oauth2.service_account import Credentials
from gspread.exceptions import APIError

import database
from config import GOOGLE_CREDENTIALS_PATH, GOOGLE_SHEET_ID, GOOGLE_SHEET_NAME
from utils import format_timestamp

logger = logging.getLogger(__name__)

HEADERS = ["ФИО", "Количество помощи"]
ORDERS_WORKSHEET_NAME = "Заказдар"
ORDERS_HEADERS = [
    "record_id",
    "Заказ №",
    "ФИО",
    "Тіркелген уақыты",
    "Статус",
    "Қайтарылған уақыты",
    "Себебі",
]
_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

_lock = asyncio.Lock()
_worksheet = None
_order_worksheet = None
_ledger_dirty = False
_MAX_RETRIES = 3
_RETRY_BACKOFF_BASE_SECONDS = 1.5
_RETRYABLE_NETWORK_EXCEPTIONS = (
    requests.exceptions.ConnectionError,
    requests.exceptions.Timeout,
)


def _is_retryable_api_error(exc: Exception) -> bool:
    if not isinstance(exc, APIError):
        return False
    try:
        status = exc.response.status_code
    except Exception:
        return False
    return status == 429 or 500 <= status < 600


def _with_retry(func, *args, **kwargs):
    last_exc: Optional[Exception] = None
    for attempt in range(1, _MAX_RETRIES + 1):
        try:
            return func(*args, **kwargs)
        except APIError as exc:
            last_exc = exc
            if not _is_retryable_api_error(exc) or attempt == _MAX_RETRIES:
                raise
        except _RETRYABLE_NETWORK_EXCEPTIONS as exc:
            last_exc = exc
            if attempt == _MAX_RETRIES:
                raise
        delay = _RETRY_BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))
        logger.warning(
            "Google Sheets уақытша қатесі (әрекет %s/%s), %.1f секундтан кейін қайталанады: %s",
            attempt, _MAX_RETRIES, delay, last_exc,
        )
        time.sleep(delay)
    if last_exc:
        raise last_exc
    raise RuntimeError("Google Sheets request failed without an exception")


def _get_worksheet():
    """Return the employee-count worksheet, creating it if necessary."""
    global _worksheet
    if _worksheet is not None:
        return _worksheet

    if not GOOGLE_SHEET_ID:
        raise RuntimeError(".env файлында GOOGLE_SHEET_ID көрсетілмеген")

    creds = Credentials.from_service_account_file(GOOGLE_CREDENTIALS_PATH, scopes=_SCOPES)
    client = gspread.authorize(creds)
    spreadsheet = client.open_by_key(GOOGLE_SHEET_ID)

    titles = [ws.title for ws in _with_retry(spreadsheet.worksheets)]
    if GOOGLE_SHEET_NAME in titles:
        ws = _with_retry(spreadsheet.worksheet, GOOGLE_SHEET_NAME)
    else:
        ws = _with_retry(
            spreadsheet.add_worksheet,
            title=GOOGLE_SHEET_NAME,
            rows=1000,
            cols=len(HEADERS),
        )

    first_row = _with_retry(ws.row_values, 1)
    if first_row[: len(HEADERS)] != HEADERS:
        _with_retry(ws.update, values=[HEADERS], range_name="A1")
        logger.info("Google Sheets баған тақырыптары орнатылды")

    # If an older version left extra header columns, clear only their header
    # cells. Existing employee rows and their values are not touched.
    if len(first_row) > len(HEADERS) and any(first_row[len(HEADERS):]):
        start_col = len(HEADERS) + 1
        end_col = len(first_row)
        start_letter = _column_letter(start_col)
        end_letter = _column_letter(end_col)
        _with_retry(ws.batch_clear, [f"{start_letter}1:{end_letter}1"])

    _worksheet = ws
    logger.info(
        "Google Sheets дайын: spreadsheet=%s, worksheet=%s",
        GOOGLE_SHEET_ID,
        GOOGLE_SHEET_NAME,
    )
    return _worksheet


def _get_orders_worksheet():
    global _order_worksheet
    if _order_worksheet is not None:
        return _order_worksheet

    base_ws = _get_worksheet()
    spreadsheet = base_ws.spreadsheet
    titles = [ws.title for ws in _with_retry(spreadsheet.worksheets)]
    if ORDERS_WORKSHEET_NAME in titles:
        ws = _with_retry(spreadsheet.worksheet, ORDERS_WORKSHEET_NAME)
    else:
        ws = _with_retry(
            spreadsheet.add_worksheet,
            title=ORDERS_WORKSHEET_NAME,
            rows=1000,
            cols=len(ORDERS_HEADERS),
        )

    first_row = _with_retry(ws.row_values, 1)
    if first_row[: len(ORDERS_HEADERS)] != ORDERS_HEADERS:
        _with_retry(ws.update, values=[ORDERS_HEADERS], range_name="A1")
    _order_worksheet = ws
    return ws


def _column_letter(number: int) -> str:
    result = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        result = chr(65 + remainder) + result
    return result


def _find_row_by_name_sync(ws, name: str) -> Optional[int]:
    target = " ".join(name.split()).casefold()
    names = _with_retry(ws.col_values, 1)
    for row_number, value in enumerate(names[1:], start=2):
        if value and " ".join(value.split()).casefold() == target:
            return row_number
    return None


def _set_employee_count_sync(name: str, count: int) -> int:
    ws = _get_worksheet()
    row = _find_row_by_name_sync(ws, name)
    if row is None:
        _with_retry(ws.append_row, [name, int(count)])
        row = len(_with_retry(ws.col_values, 1))
    else:
        _with_retry(ws.update_cell, row, 2, int(count))
    return int(count)


def _increment_employee_count_sync(name: str, order_number: str) -> int:
    ws = _get_worksheet()
    row = _find_row_by_name_sync(ws, name)
    if row is None:
        _with_retry(ws.append_row, [name, 1])
        logger.info("Жаңа қызметкер қосылды: %s (заказ №%s)", name, order_number)
        return 1

    raw_count = _with_retry(ws.cell, row, 2).value or "0"
    try:
        new_count = int(raw_count) + 1
    except (ValueError, TypeError):
        raise ValueError(
            f"Google Sheets ішіндегі {name!r} қызметкерінің саны бүтін сан емес: {raw_count!r}"
        )
    _with_retry(ws.update_cell, row, 2, new_count)
    return new_count


def _get_employees_for_sync_sync() -> List[Dict[str, object]]:
    ws = _get_worksheet()
    values = _with_retry(ws.get_all_values)
    employees: List[Dict[str, object]] = []
    for row_number, row in enumerate(values[1:], start=2):
        if not row or not row[0].strip():
            continue
        raw_count = row[1].strip() if len(row) > 1 else "0"
        try:
            count: Optional[int] = int(raw_count)
            if count < 0:
                raise ValueError("negative count")
        except (ValueError, TypeError):
            count = None
        employees.append({"row": row_number, "name": row[0].strip(), "count": count})
    return employees


def _get_all_employees_sync() -> List[dict]:
    employees = []
    for employee in _get_employees_for_sync_sync():
        count = employee["count"]
        employees.append(
            {"name": employee["name"], "count": count if count is not None else 0}
        )
    return employees


def _write_count_if_unchanged_sync(row_number: int, previous: int, new_count: int) -> bool:
    """Avoid overwriting a second edit made by a spreadsheet user mid-sync."""
    ws = _get_worksheet()
    current_raw = _with_retry(ws.cell, row_number, 2).value or "0"
    try:
        current = int(current_raw)
    except (ValueError, TypeError):
        return False
    if current != previous:
        logger.warning(
            "Google Sheets жолы %s синхрондау кезінде өзгерді; келесі айналымда қайта тексеріледі",
            row_number,
        )
        return False
    _with_retry(ws.update_cell, row_number, 2, int(new_count))
    return True


def _refresh_order_ledger_sync(orders: List[dict]) -> None:
    ws = _get_orders_worksheet()
    rows = [ORDERS_HEADERS]
    for order in orders:
        rows.append(
            [
                order.get("record_id") or "",
                order.get("order_number") or "",
                order.get("employee_name") or "",
                order.get("created_at") or "",
                "Белсенді" if order.get("status") == "active" else "Қайтарылды",
                order.get("cancelled_at") or "",
                order.get("cancellation_reason") or "",
            ]
        )
    _with_retry(ws.clear)
    _with_retry(ws.update, values=rows, range_name="A1")
    logger.info("Заказдар парағы жаңартылды: %s жазба", len(rows) - 1)


async def refresh_order_ledger() -> None:
    global _ledger_dirty
    orders = await database.get_all_orders()
    async with _lock:
        try:
            await asyncio.to_thread(_refresh_order_ledger_sync, orders)
            _ledger_dirty = False
        except Exception:
            _ledger_dirty = True
            raise


async def sync_sheet_changes() -> List[dict]:
    """Check manual employee-count edits and apply them to SQLite.

    Returns adjustments with employee names and cancelled order rows, allowing
    the bot to notify its administrators. This function is safe to call at
    startup and repeatedly from the background task.
    """
    global _ledger_dirty
    adjustments: List[dict] = []

    async with _lock:
        employees = await asyncio.to_thread(_get_employees_for_sync_sync)
        for employee in employees:
            name = str(employee["name"])
            sheet_count = employee["count"]
            row_number = int(employee["row"])
            if sheet_count is None:
                logger.error(
                    "Google Sheets-та %s қызметкерінің саны бүтін сан емес; жол өткізіліп кетті",
                    name,
                )
                continue

            result = await database.apply_sheet_count_change(
                name, int(sheet_count), format_timestamp()
            )
            final_count = int(result["count"])
            if final_count != int(sheet_count):
                written = await asyncio.to_thread(
                    _write_count_if_unchanged_sync,
                    row_number,
                    int(sheet_count),
                    final_count,
                )
                if written:
                    await database.mark_employee_sheet_count_synced(
                        name, final_count, format_timestamp()
                    )

            cancelled = result.get("cancelled_orders") or []
            previous = result.get("previous_count")
            if cancelled:
                _ledger_dirty = True
            # Азайтылса, өшіретін заказ табылмаса да админге хабарлаймыз.
            if cancelled or (previous is not None and int(sheet_count) < previous):
                adjustments.append(
                    {
                        "name": name,
                        "previous_count": result.get("previous_count"),
                        "count": final_count,
                        "cancelled_orders": cancelled,
                        "manual_removed": result.get("manual_removed", 0),
                    }
                )

        if _ledger_dirty:
            try:
                orders = await database.get_all_orders()
                await asyncio.to_thread(_refresh_order_ledger_sync, orders)
                _ledger_dirty = False
            except Exception:
                # A cancelled DB row is retained even if the audit worksheet is
                # temporarily unavailable. The next polling cycle retries it.
                logger.exception("Заказдар audit парағын жаңарту сәтсіз; қайта әрекет жасалады")

    return adjustments


async def add_help_record(name: str, order_number: str) -> int:
    """Update the sheet to the DB-derived total after an order was saved.

    If the sheet-state migration has not yet been initialized (for example,
    Google Sheets was temporarily unavailable at startup), fall back to the
    old increment behavior and then establish the synchronization baseline.
    """
    timestamp = format_timestamp()

    async with _lock:
        target_count = await database.get_employee_display_count(name)
        if target_count is None:
            total_count = await asyncio.to_thread(
                _increment_employee_count_sync, name, order_number
            )
        else:
            total_count = await asyncio.to_thread(
                _set_employee_count_sync, name, int(target_count)
            )

        await database.mark_employee_sheet_count_synced(name, total_count, timestamp)
        global _ledger_dirty
        _ledger_dirty = True
        try:
            orders = await database.get_all_orders()
            await asyncio.to_thread(_refresh_order_ledger_sync, orders)
            _ledger_dirty = False
        except Exception:
            # The count itself is already written; keep the order ledger dirty
            # so the background synchronization retries it next time.
            logger.exception("Заказдар парағы жаңартылмады; фондық цикл қайта көреді")

    logger.info(
        "Google Sheets саны жаңартылды: %s -> %s (заказ №%s)",
        name,
        total_count,
        order_number,
    )
    return total_count


async def get_all_employees() -> List[dict]:
    """Return employee rows as [{'name': ..., 'count': ...}, ...]."""
    async with _lock:
        return await asyncio.to_thread(_get_all_employees_sync)
