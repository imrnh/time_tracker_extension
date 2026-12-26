"""Monthly backup document helpers.

Backup data is stored as one JSON document per device and UTC calendar month.
The month bucket for a record is determined in UTC+0, independent of the local
time zone used for dashboard display.
"""

from __future__ import annotations

import copy
import re
from datetime import datetime, timezone
from typing import Any

MONTH_FILE_RE = re.compile(r"^(?P<device>.+)_(?P<month>\d{4}-\d{2})\.json$")
PLAIN_MONTH_FILE_RE = re.compile(r"^(?P<month>\d{4}-\d{2})\.json$")
LEGACY_DEVICE_FILE_RE = re.compile(r"^(?P<device>.+)\.json$")


def month_key(ts: Any) -> str:
    """Return the UTC+0 ``YYYY-MM`` month bucket for an epoch timestamp."""
    try:
        value = float(ts)
    except (TypeError, ValueError):
        value = 0.0
    return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m")


def valid_month_key(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) != 7 or text[4] != "-":
        return None
    year, month = text[:4], text[5:]
    if not (year.isdigit() and month.isdigit()):
        return None
    if not (1 <= int(month) <= 12):
        return None
    return f"{year}-{month}"


def monthly_filename(device_id: str, month: str) -> str:
    """Filename for one device's monthly backup document."""
    return f"{device_id}_{month}.json"


def parse_monthly_filename(name: str) -> tuple[str, str] | None:
    """Return ``(device_id, month)`` for a monthly filename, else ``None``.

    Both ``<device>_<YYYY-MM>.json`` and a plain ``<YYYY-MM>.json`` (used by
    some older hand-made/experimental layouts) are recognized. A legacy file
    named only ``<device>.json`` is not a monthly file.
    """
    if not isinstance(name, str) or not name.endswith(".json"):
        return None
    match = MONTH_FILE_RE.match(name)
    if match:
        month = valid_month_key(match.group("month"))
        if month:
            return match.group("device"), month
        return None
    match = PLAIN_MONTH_FILE_RE.match(name)
    if match:
        month = valid_month_key(match.group("month"))
        if month:
            return "", month
    return None


def legacy_device_id(name: str) -> str | None:
    """Return the device id of a legacy ``<device>.json`` backup filename."""
    if not isinstance(name, str) or not name.endswith(".json"):
        return None
    if parse_monthly_filename(name) is not None:
        return None
    match = LEGACY_DEVICE_FILE_RE.match(name)
    if not match:
        return None
    device = match.group("device")
    return device or None


def month_keys_between(start_ts: float, end_ts: float) -> list[str]:
    """UTC+0 month keys overlapping ``[start_ts, end_ts)``."""
    if end_ts <= start_ts:
        return [month_key(start_ts)]
    start = datetime.fromtimestamp(float(start_ts), tz=timezone.utc)
    # The end boundary is exclusive; the last included instant is just before it.
    end = datetime.fromtimestamp(float(end_ts) - 1e-6, tz=timezone.utc)
    keys: list[str] = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        keys.append(f"{year:04d}-{month:02d}")
        month += 1
        if month > 12:
            month = 1
            year += 1
    return keys


def entry_month(entry: dict[str, Any]) -> str:
    """UTC+0 month bucket for an entry record (by start timestamp)."""
    ts = entry.get("start_ts")
    try:
        value = float(ts)
    except (TypeError, ValueError):
        value = None
    if value is None:
        ts = entry.get("updated_at", entry.get("created_at", 0.0))
    return month_key(ts)


def entry_fallback_month(entry: dict[str, Any]) -> str:
    return month_key(entry.get("updated_at", entry.get("created_at", 0.0)))


def group_entries_by_month(entries: list[Any]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        key = entry_month(entry)
        grouped.setdefault(key, []).append(copy.deepcopy(entry))
    return grouped


def make_month_doc(
    *,
    device_id: str,
    month: str,
    projects: list[Any],
    task_types: list[Any],
    entries: list[Any],
    generated_at: float,
    schema: int = 1,
) -> dict[str, Any]:
    return {
        "schema": schema,
        "device_id": device_id,
        "month": month,
        "generated_at": generated_at,
        "projects": copy.deepcopy(projects),
        "task_types": copy.deepcopy(task_types),
        "entries": copy.deepcopy(entries),
    }


def split_legacy_doc(doc: dict[str, Any], *, device_id: str = "", fallback_now: float = 0.0) -> dict[str, dict[str, Any]]:
    """Convert a legacy single-device backup document into monthly docs.

    Entries are grouped by their start timestamp in UTC+0. Projects and task
    types are copied into every month document so any month can be restored or
    aggregated independently. Empty legacy backups still produce the month in
    which they were generated.
    """
    if not isinstance(doc, dict):
        return {}
    dev = str(doc.get("device_id") or device_id or "")
    projects = doc.get("projects") if isinstance(doc.get("projects"), list) else []
    task_types = doc.get("task_types") if isinstance(doc.get("task_types"), list) else []
    entries = doc.get("entries") if isinstance(doc.get("entries"), list) else []
    schema = doc.get("schema", 1)
    generated_at = doc.get("generated_at", fallback_now)
    grouped = group_entries_by_month(entries)
    if not grouped:
        explicit = valid_month_key(doc.get("month"))
        fallback_month = explicit or month_key(generated_at if generated_at else fallback_now)
        grouped = {fallback_month: []}
    docs: dict[str, dict[str, Any]] = {}
    for month, month_entries in grouped.items():
        docs[month] = make_month_doc(
            device_id=dev,
            month=month,
            projects=projects,
            task_types=task_types,
            entries=month_entries,
            generated_at=generated_at if isinstance(generated_at, (int, float)) else fallback_now,
            schema=int(schema) if isinstance(schema, (int, float)) else 1,
        )
    return docs
