"""Local data store, validation, merge logic, and report calculations."""

from __future__ import annotations

import calendar
import copy
import json
import math
import os
import stat
import tempfile
import threading
import time
import uuid
from datetime import date, datetime, time as dt_time, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .backup import (
    group_entries_by_month,
    make_month_doc,
    month_key,
    month_keys_between,
)
from .constants import MAX_NAME_LENGTH, SCHEMA_VERSION

WEEKDAYS_ABBR = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MONTHS_ABBR = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)
MONTHS_FULL = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)
VALID_PERIODS = ("day", "week", "month", "year")
VALID_WEEK_STARTS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)
_WEEK_START_ALIASES = {
    "mon": "monday",
    "tue": "tuesday",
    "tues": "tuesday",
    "wed": "wednesday",
    "thu": "thursday",
    "thur": "thursday",
    "thurs": "thursday",
    "fri": "friday",
    "sat": "saturday",
    "sun": "sunday",
}
DEFAULT_WEEK_START = "saturday"
_WEEKDAY_INDEX = {name: index for index, name in enumerate(VALID_WEEK_STARTS)}


def normalize_week_start(value: Any, *, strict: bool = True) -> str:
    """Normalize a weekday name/abbreviation to its lowercase full name."""
    if isinstance(value, str):
        text = value.strip().lower()
        text = _WEEK_START_ALIASES.get(text, text)
        if text in _WEEKDAY_INDEX:
            return text
    if strict:
        raise StoreError("Choose a valid week start day.")
    return DEFAULT_WEEK_START


class StoreError(ValueError):
    """A user-facing validation or state error."""


def _new_id() -> str:
    return str(uuid.uuid4())


def get_local_tz():
    """Return the system time zone with DST rules when possible."""
    tz_env = os.environ.get("TZ", "").strip()
    if tz_env:
        name = tz_env.lstrip(":")
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            pass

    try:
        target = os.path.realpath("/etc/localtime")
        marker = "/zoneinfo/"
        if marker in target:
            return ZoneInfo(target.split(marker, 1)[1])
    except (OSError, ZoneInfoNotFoundError, ValueError):
        pass

    try:
        with open("/etc/timezone", "r", encoding="utf-8") as handle:
            name = handle.read().strip()
        if name:
            return ZoneInfo(name)
    except (OSError, ZoneInfoNotFoundError, ValueError):
        pass

    return datetime.now().astimezone().tzinfo or ZoneInfo("UTC")


def _clean_name(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise StoreError(f"{label} is required.")
    name = value.strip()
    if not name:
        raise StoreError(f"{label} is required.")
    if len(name) > MAX_NAME_LENGTH:
        raise StoreError(f"{label} must be {MAX_NAME_LENGTH} characters or fewer.")
    if any(ord(ch) < 32 for ch in name):
        raise StoreError(f"{label} contains invalid characters.")
    return name


def _finite(value: Any, label: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise StoreError(f"{label} is not valid.") from exc
    if not math.isfinite(number):
        raise StoreError(f"{label} is not valid.")
    return number


def _round_seconds(value: float) -> int:
    """Round a non-negative duration conventionally, including exact halves."""
    return int(math.floor(value + 0.5))


def _add_months(start: datetime, months: int) -> datetime:
    index = start.year * 12 + (start.month - 1) + months
    year, month0 = divmod(index, 12)
    month = month0 + 1
    day = min(start.day, calendar.monthrange(year, month)[1])
    return start.replace(year=year, month=month, day=day)


VALID_MODES = ("time_tracker", "timer")
MAX_COUNTDOWN_SECONDS = 7 * 24 * 60 * 60  # 7 days


def _default_state(device_id: str) -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "device_id": device_id,
        "projects": [],
        "task_types": [],
        "entries": [],
        "active": None,
        "mode": "time_tracker",
        "countdown": None,
        "cloud_provider": "github",
        "week_start": DEFAULT_WEEK_START,
        "github": {"client_id": "", "login": "", "repo": None},
        "google_drive": {"client_id": "", "login": "", "repo": None},
        "sync_pending": False,
        "last_sync_ts": 0.0,
        "last_sync_error": "",
        "extension_enabled_attempted": False,
    }


def default_data_dir() -> str:
    base = os.environ.get("GNOME_TIME_TRACKER_DATA_DIR")
    if base:
        return os.path.abspath(os.path.expanduser(base))
    xdg = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    return os.path.join(xdg, "gnome-time-tracker")


def _utc_stamp(now: float, tz) -> str:
    return datetime.fromtimestamp(now, tz=tz).strftime("%Y-%m-%d %H:%M:%S %Z")


class Store:
    """Thread-safe JSON state store.

    All public methods take ``self.lock``. Callers that need several reads to
    be consistent can hold ``store.lock`` themselves (it is re-entrant).
    """

    def __init__(
        self,
        data_dir: str | None = None,
        *,
        tz=None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.data_dir = os.path.abspath(os.path.expanduser(data_dir)) if data_dir else default_data_dir()
        os.makedirs(self.data_dir, mode=0o700, exist_ok=True)
        try:
            os.chmod(self.data_dir, 0o700)
        except OSError:
            pass
        self.path = os.path.join(self.data_dir, "data.json")
        self.lock = threading.RLock()
        self.tz = tz or get_local_tz()
        self._clock = clock or time.time
        self.data_version = 0
        self.state = self._load()

    # ------------------------------------------------------------------ load/save
    def _load(self) -> dict[str, Any]:
        if not os.path.exists(self.path):
            state = _default_state(_new_id())
            self.state = state
            self._save_locked()
            return state
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                loaded = json.load(handle)
        except (OSError, ValueError) as exc:
            raise StoreError(f"Cannot read data file {self.path}: {exc}") from exc
        if not isinstance(loaded, dict):
            raise StoreError(f"Data file {self.path} is not valid.")
        base = _default_state(_new_id())
        state: dict[str, Any] = {}
        for key, default in base.items():
            value = loaded.get(key, copy.deepcopy(default))
            if key == "device_id" and not value:
                value = default
            if key in ("github", "google_drive"):
                config = dict(default)
                if isinstance(value, dict):
                    config.update({k: value[k] for k in ("client_id", "login", "repo") if k in value})
                value = config
            state[key] = value
        if state["cloud_provider"] not in ("github", "google_drive"):
            state["cloud_provider"] = "github"
        state["week_start"] = normalize_week_start(state.get("week_start"), strict=False)
        state["schema"] = SCHEMA_VERSION
        for key in ("projects", "task_types", "entries"):
            if not isinstance(state[key], list):
                state[key] = []
        if state["active"] is not None and not isinstance(state["active"], dict):
            state["active"] = None
        if state["mode"] not in VALID_MODES:
            state["mode"] = "time_tracker"
        if state["countdown"] is not None:
            cd = state["countdown"]
            if not isinstance(cd, dict):
                state["countdown"] = None
            else:
                try:
                    duration = float(cd.get("duration_ts", 0.0))
                    started = float(cd.get("started_ts", 0.0))
                    end = float(cd.get("end_ts", 0.0))
                    if not all(math.isfinite(v) for v in (duration, started, end)):
                        raise ValueError
                    if duration <= 0 or started <= 0 or end <= 0:
                        raise ValueError
                    state["countdown"] = {
                        "duration_ts": duration,
                        "started_ts": started,
                        "end_ts": end,
                    }
                except (TypeError, ValueError):
                    state["countdown"] = None
        for provider in ("github", "google_drive"):
            if state[provider].get("repo") is not None and not isinstance(state[provider]["repo"], dict):
                state[provider]["repo"] = None
        return state

    def _save_locked(self) -> None:
        payload = json.dumps(self.state, indent=2, ensure_ascii=False)
        fd, tmp_path = tempfile.mkstemp(prefix=".data.", suffix=".tmp", dir=self.data_dir)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def save(self) -> None:
        with self.lock:
            self._save_locked()

    def now(self) -> float:
        return float(self._clock())

    # ------------------------------------------------------------------ lookups
    def _require_active_project(self, project_id: str) -> dict[str, Any]:
        for project in self.state["projects"]:
            if project.get("id") == project_id and not project.get("deleted", False):
                return project
        raise StoreError("Choose an active project.")

    def _require_active_task_type(self, task_type_id: str) -> dict[str, Any]:
        for task_type in self.state["task_types"]:
            if task_type.get("id") == task_type_id and not task_type.get("deleted", False):
                return task_type
        raise StoreError("Choose an active task type.")

    def _require_task_pair(self, project_id: str, task_type_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
        project = self._require_active_project(project_id)
        task_type = self._require_active_task_type(task_type_id)
        if task_type.get("project_id") != project.get("id"):
            raise StoreError("The task type does not belong to the selected project.")
        return project, task_type

    def _find_entry(self, entry_id: str, *, active_only: bool = True) -> dict[str, Any]:
        for entry in self.state["entries"]:
            if entry.get("id") != entry_id:
                continue
            if active_only and entry.get("deleted", False):
                break
            return entry
        raise StoreError("Entry not found.")

    def _duplicate_project(self, name: str, *, exclude_id: str | None = None) -> bool:
        folded = name.casefold()
        return any(
            not p.get("deleted", False)
            and p.get("id") != exclude_id
            and str(p.get("name", "")).strip().casefold() == folded
            for p in self.state["projects"]
        )

    def _duplicate_task_type(self, project_id: str, name: str, *, exclude_id: str | None = None) -> bool:
        folded = name.casefold()
        return any(
            not t.get("deleted", False)
            and t.get("project_id") == project_id
            and t.get("id") != exclude_id
            and str(t.get("name", "")).strip().casefold() == folded
            for t in self.state["task_types"]
        )

    def _active_uses_project(self, project_id: str) -> bool:
        active = self.state.get("active")
        return bool(active and active.get("project_id") == project_id)

    def _active_uses_task_type(self, task_type_id: str) -> bool:
        active = self.state.get("active")
        return bool(active and active.get("task_type_id") == task_type_id)

    def _validate_entry_values(
        self,
        *,
        task_name: Any,
        project_id: Any,
        task_type_id: Any,
        start_ts: Any,
        end_ts: Any,
        now: float,
    ) -> tuple[str, str, str, float, float]:
        clean_task = _clean_name(task_name, "Task name")
        if not isinstance(project_id, str) or not isinstance(task_type_id, str):
            raise StoreError("Choose a project and task type.")
        self._require_task_pair(project_id, task_type_id)
        start = _finite(start_ts, "Start time")
        end = _finite(end_ts, "End time")
        if start <= 0 or end <= 0:
            raise StoreError("Start and end times are required.")
        if start >= end:
            raise StoreError("End time must be after the start time.")
        if end > now + 2.0:
            raise StoreError("End time cannot be in the future.")
        return clean_task, project_id, task_type_id, start, end

    def _commit_backup_change(self, now: float) -> None:
        self.state["sync_pending"] = True
        self.data_version += 1
        self._save_locked()

    # ------------------------------------------------------------------ project/task type mutations
    def add_project(self, name: str) -> dict[str, Any]:
        clean = _clean_name(name, "Project name")
        with self.lock:
            if self._duplicate_project(clean):
                raise StoreError("A project with this name already exists.")
            now = self.now()
            project = {
                "id": _new_id(),
                "name": clean,
                "created_at": now,
                "updated_at": now,
                "deleted": False,
            }
            self.state["projects"].append(project)
            self._commit_backup_change(now)
            return copy.deepcopy(project)

    def rename_project(self, project_id: str, name: str) -> dict[str, Any]:
        clean = _clean_name(name, "Project name")
        with self.lock:
            project = self._require_active_project(project_id)
            if self._duplicate_project(clean, exclude_id=project_id):
                raise StoreError("A project with this name already exists.")
            now = self.now()
            project["name"] = clean
            project["updated_at"] = now
            self._commit_backup_change(now)
            return copy.deepcopy(project)

    def delete_project(self, project_id: str) -> None:
        with self.lock:
            project = self._require_active_project(project_id)
            if self._active_uses_project(project_id):
                raise StoreError("Stop the running timer before removing this project.")
            now = self.now()
            project["deleted"] = True
            project["updated_at"] = now
            for task_type in self.state["task_types"]:
                if task_type.get("project_id") == project_id and not task_type.get("deleted", False):
                    task_type["deleted"] = True
                    task_type["updated_at"] = now
            self._commit_backup_change(now)

    def add_task_type(self, project_id: str, name: str) -> dict[str, Any]:
        clean = _clean_name(name, "Task type name")
        with self.lock:
            project = self._require_active_project(project_id)
            if self._duplicate_task_type(project["id"], clean):
                raise StoreError("This project already has a task type with this name.")
            now = self.now()
            task_type = {
                "id": _new_id(),
                "project_id": project["id"],
                "name": clean,
                "created_at": now,
                "updated_at": now,
                "deleted": False,
            }
            self.state["task_types"].append(task_type)
            self._commit_backup_change(now)
            return copy.deepcopy(task_type)

    def rename_task_type(self, task_type_id: str, name: str) -> dict[str, Any]:
        clean = _clean_name(name, "Task type name")
        with self.lock:
            task_type = self._require_active_task_type(task_type_id)
            project_id = task_type["project_id"]
            self._require_active_project(project_id)
            if self._duplicate_task_type(project_id, clean, exclude_id=task_type_id):
                raise StoreError("This project already has a task type with this name.")
            now = self.now()
            task_type["name"] = clean
            task_type["updated_at"] = now
            self._commit_backup_change(now)
            return copy.deepcopy(task_type)

    def delete_task_type(self, task_type_id: str) -> None:
        with self.lock:
            task_type = self._require_active_task_type(task_type_id)
            if self._active_uses_task_type(task_type_id):
                raise StoreError("Stop the running timer before removing this task type.")
            now = self.now()
            task_type["deleted"] = True
            task_type["updated_at"] = now
            self._commit_backup_change(now)

    # ------------------------------------------------------------------ timer and entries
    def start_timer(self, task_name: Any, project_id: Any, task_type_id: Any, start_ts: Any = 0.0) -> dict[str, Any]:
        clean_task = _clean_name(task_name, "Task name")
        if not isinstance(project_id, str) or not isinstance(task_type_id, str):
            raise StoreError("Choose a project and task type.")
        with self.lock:
            if self.state.get("active"):
                raise StoreError("A timer is already running.")
            self._require_task_pair(project_id, task_type_id)
            now = self.now()
            start = _finite(start_ts, "Start time")
            if start == 0:
                start = now
            if start <= 0:
                raise StoreError("Start time is not valid.")
            if start > now + 2.0:
                raise StoreError("Start time cannot be in the future.")
            active = {
                "project_id": project_id,
                "task_type_id": task_type_id,
                "task_name": clean_task,
                "start_ts": float(start),
            }
            self.state["active"] = active
            self._save_locked()
            return copy.deepcopy(active)

    def stop_timer(self) -> dict[str, Any]:
        with self.lock:
            active = self.state.get("active")
            if not active:
                raise StoreError("No timer is running.")
            now = self.now()
            start = float(active["start_ts"])
            end = max(now, start + 1.0)
            # The project/type could only be archived by direct file edits.
            self._require_task_pair(active["project_id"], active["task_type_id"])
            entry = {
                "id": _new_id(),
                "project_id": active["project_id"],
                "task_type_id": active["task_type_id"],
                "task_name": active["task_name"],
                "start_ts": start,
                "end_ts": end,
                "source": "timer",
                "created_at": now,
                "updated_at": now,
                "deleted": False,
            }
            self.state["entries"].append(entry)
            self.state["active"] = None
            self._commit_backup_change(now)
            return copy.deepcopy(entry)

    # ------------------------------------------------------------------ mode and countdown
    def set_mode(self, mode: Any) -> None:
        if mode not in VALID_MODES:
            raise StoreError("Invalid mode.")
        with self.lock:
            if self.state.get("active") or self.state.get("countdown"):
                raise StoreError("Stop the running timer before switching modes.")
            self.state["mode"] = mode
            self._save_locked()

    def start_countdown(self, duration_seconds: Any) -> dict[str, Any]:
        duration = _finite(duration_seconds, "Duration")
        if duration <= 0:
            raise StoreError("Duration must be positive.")
        if duration > MAX_COUNTDOWN_SECONDS:
            raise StoreError("Duration cannot exceed 7 days.")
        with self.lock:
            if self.state.get("active"):
                raise StoreError("Stop the running timer before starting a countdown.")
            if self.state.get("countdown"):
                raise StoreError("A countdown is already running.")
            # Starting a countdown implicitly selects Timer mode. Validation
            # and concurrency guards above run before this state change.
            self.state["mode"] = "timer"
            now = self.now()
            countdown = {
                "duration_ts": duration,
                "started_ts": now,
                "end_ts": now + duration,
            }
            self.state["countdown"] = countdown
            self._save_locked()
            return copy.deepcopy(countdown)

    def cancel_countdown(self) -> None:
        with self.lock:
            if self.state.get("countdown"):
                self.state["countdown"] = None
                self._save_locked()

    def expire_countdown(self) -> bool:
        with self.lock:
            countdown = self.state.get("countdown")
            if not countdown:
                return False
            if float(countdown["end_ts"]) <= self.now():
                self.state["countdown"] = None
                self._save_locked()
                return True
            return False

    def get_countdown(self) -> dict[str, Any] | None:
        with self.lock:
            countdown = self.state.get("countdown")
            return copy.deepcopy(countdown) if countdown else None

    def add_manual_entry(
        self,
        task_name: Any,
        project_id: Any,
        task_type_id: Any,
        start_ts: Any,
        end_ts: Any,
    ) -> dict[str, Any]:
        with self.lock:
            now = self.now()
            clean_task, project_id, task_type_id, start, end = self._validate_entry_values(
                task_name=task_name,
                project_id=project_id,
                task_type_id=task_type_id,
                start_ts=start_ts,
                end_ts=end_ts,
                now=now,
            )
            entry = {
                "id": _new_id(),
                "project_id": project_id,
                "task_type_id": task_type_id,
                "task_name": clean_task,
                "start_ts": start,
                "end_ts": end,
                "source": "manual",
                "created_at": now,
                "updated_at": now,
                "deleted": False,
            }
            self.state["entries"].append(entry)
            self._commit_backup_change(now)
            return copy.deepcopy(entry)

    def update_entry(
        self,
        entry_id: str,
        task_name: Any,
        project_id: Any,
        task_type_id: Any,
        start_ts: Any,
        end_ts: Any,
    ) -> dict[str, Any]:
        with self.lock:
            entry = self._find_entry(entry_id)
            now = self.now()
            clean_task, project_id, task_type_id, start, end = self._validate_entry_values(
                task_name=task_name,
                project_id=project_id,
                task_type_id=task_type_id,
                start_ts=start_ts,
                end_ts=end_ts,
                now=now,
            )
            entry.update(
                {
                    "task_name": clean_task,
                    "project_id": project_id,
                    "task_type_id": task_type_id,
                    "start_ts": start,
                    "end_ts": end,
                    "updated_at": now,
                }
            )
            self._commit_backup_change(now)
            return copy.deepcopy(entry)

    def delete_entry(self, entry_id: str) -> None:
        with self.lock:
            entry = self._find_entry(entry_id)
            now = self.now()
            entry["deleted"] = True
            entry["updated_at"] = now
            self._commit_backup_change(now)

    # ------------------------------------------------------------------ read helpers
    def active_projects_nested(self) -> list[dict[str, Any]]:
        with self.lock:
            by_project: dict[str, list[dict[str, str]]] = {}
            for task_type in self.state["task_types"]:
                if not task_type.get("deleted", False):
                    by_project.setdefault(task_type["project_id"], []).append(
                        {"id": task_type["id"], "name": task_type["name"]}
                    )
            projects = []
            for project in self.state["projects"]:
                if project.get("deleted", False):
                    continue
                types = sorted(
                    by_project.get(project["id"], []),
                    key=lambda item: item["name"].casefold(),
                )
                projects.append(
                    {"id": project["id"], "name": project["name"], "task_types": types}
                )
            projects.sort(key=lambda item: item["name"].casefold())
            return projects

    def get_active(self) -> dict[str, Any] | None:
        with self.lock:
            active = self.state.get("active")
            return copy.deepcopy(active) if active else None

    def _name_maps(self) -> tuple[dict[str, str], dict[str, str]]:
        projects = {p["id"]: p.get("name", "") for p in self.state["projects"]}
        types = {t["id"]: t.get("name", "") for t in self.state["task_types"]}
        return projects, types

    def get_entries(self, project_id: str) -> list[dict[str, Any]]:
        with self.lock:
            projects, types = self._name_maps()
            now = self.now()
            # Last 30 local calendar days: today plus the previous 29 days.
            # The cutoff is local midnight 29 days before today.
            local_today = datetime.fromtimestamp(now, tz=self.tz).date()
            cutoff_date = local_today - timedelta(days=29)
            cutoff = datetime.combine(cutoff_date, dt_time.min, tzinfo=self.tz).timestamp()
            result = []
            for entry in self.state["entries"]:
                if entry.get("deleted", False):
                    continue
                if project_id and entry.get("project_id") != project_id:
                    continue
                start = float(entry.get("start_ts", 0.0))
                if start < cutoff or start > now + 2.0:
                    continue
                end = float(entry.get("end_ts", start))
                result.append(
                    {
                        "id": entry["id"],
                        "project_id": entry["project_id"],
                        "project_name": projects.get(entry["project_id"]) or "Unknown project",
                        "task_type_id": entry["task_type_id"],
                        "task_type_name": types.get(entry["task_type_id"]) or "Unknown task type",
                        "task_name": entry.get("task_name", ""),
                        "start_ts": start,
                        "end_ts": end,
                        "duration": max(0.0, end - start),
                        "source": entry.get("source", "timer"),
                    }
                )
            result.sort(key=lambda item: (item["end_ts"], item["start_ts"]), reverse=True)
            return result

    # ------------------------------------------------------------------ reports
    def _period_window(self, period: str, offset: int, now: float) -> tuple[datetime, datetime, str]:
        if period not in VALID_PERIODS:
            raise StoreError("Invalid dashboard period.")
        tz = self.tz
        local_now = datetime.fromtimestamp(now, tz=tz)
        today = local_now.date()

        if period == "day":
            start_date = today + timedelta(days=offset)
            start = datetime.combine(start_date, dt_time.min, tzinfo=tz)
            end = datetime.combine(start_date + timedelta(days=1), dt_time.min, tzinfo=tz)
            label = (
                f"{WEEKDAYS_ABBR[start_date.weekday()]}, "
                f"{MONTHS_ABBR[start_date.month - 1]} {start_date.day}, {start_date.year}"
            )
        elif period == "week":
            week_start = normalize_week_start(
                self.state.get("week_start", DEFAULT_WEEK_START), strict=False
            )
            start_weekday = _WEEKDAY_INDEX[week_start]
            week_first = today - timedelta(
                days=(today.weekday() - start_weekday) % 7
            )
            start_date = week_first + timedelta(days=7 * offset)
            end_date = start_date + timedelta(days=7)
            start = datetime.combine(start_date, dt_time.min, tzinfo=tz)
            end = datetime.combine(end_date, dt_time.min, tzinfo=tz)
            last = end_date - timedelta(days=1)
            if start_date.year == last.year:
                label = (
                    f"{MONTHS_ABBR[start_date.month - 1]} {start_date.day} \u2013 "
                    f"{MONTHS_ABBR[last.month - 1]} {last.day}, {last.year}"
                )
            else:
                label = (
                    f"{MONTHS_ABBR[start_date.month - 1]} {start_date.day}, {start_date.year} "
                    f"\u2013 {MONTHS_ABBR[last.month - 1]} {last.day}, {last.year}"
                )
        elif period == "month":
            first = datetime(today.year, today.month, 1, tzinfo=tz)
            start = _add_months(first, offset)
            end = _add_months(start, 1)
            label = f"{MONTHS_FULL[start.month - 1]} {start.year}"
        else:  # year
            year = today.year + offset
            start = datetime(year, 1, 1, tzinfo=tz)
            end = datetime(year + 1, 1, 1, tzinfo=tz)
            label = str(year)

        return start, end, label

    def dashboard_month_keys(
        self, period: str, offset: int, now: float | None = None
    ) -> list[str]:
        """UTC+0 monthly backup keys covering a dashboard period window."""
        if period not in VALID_PERIODS:
            raise StoreError("Invalid dashboard period.")
        try:
            offset_int = int(offset)
        except (TypeError, ValueError) as exc:
            raise StoreError("Invalid dashboard offset.") from exc
        with self.lock:
            if now is None:
                now = self.now()
            start_dt, end_dt, _label = self._period_window(period, offset_int, now)
            return month_keys_between(start_dt.timestamp(), end_dt.timestamp())

    def _combined_records(
        self, extra_docs: list[dict[str, Any]] | None
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        """Combine local records with remote docs using newest updated_at per id."""
        projects_by_id: dict[str, dict[str, Any]] = {}
        types_by_id: dict[str, dict[str, Any]] = {}
        entries_by_id: dict[str, dict[str, Any]] = {}

        def apply(items: list[Any], target: dict[str, dict[str, Any]]) -> None:
            for record in items or []:
                if not isinstance(record, dict):
                    continue
                rec_id = record.get("id")
                if not isinstance(rec_id, str) or not rec_id:
                    continue
                existing = target.get(rec_id)
                if existing is None:
                    target[rec_id] = record
                    continue
                try:
                    incoming_updated = float(record.get("updated_at", 0.0))
                except (TypeError, ValueError):
                    incoming_updated = 0.0
                try:
                    existing_updated = float(existing.get("updated_at", 0.0))
                except (TypeError, ValueError):
                    existing_updated = 0.0
                if incoming_updated > existing_updated:
                    target[rec_id] = record

        apply(self.state["projects"], projects_by_id)
        apply(self.state["task_types"], types_by_id)
        apply(self.state["entries"], entries_by_id)
        for doc in extra_docs or []:
            if not isinstance(doc, dict):
                continue
            apply(doc.get("projects"), projects_by_id)
            apply(doc.get("task_types"), types_by_id)
            apply(doc.get("entries"), entries_by_id)
        return (
            list(projects_by_id.values()),
            list(types_by_id.values()),
            list(entries_by_id.values()),
        )

    def compute_report(
        self,
        period: str,
        offset: int,
        now: float | None = None,
        extra_docs: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Compute a dashboard report.

        ``extra_docs`` are optional monthly backup documents (for example
        fetched from other devices). They are combined read-only with local
        records; the newest ``updated_at`` per record id wins.
        """
        if period not in VALID_PERIODS:
            raise StoreError("Invalid dashboard period.")
        try:
            offset_int = int(offset)
        except (TypeError, ValueError) as exc:
            raise StoreError("Invalid dashboard offset.") from exc
        with self.lock:
            if now is None:
                now = self.now()
            start_dt, end_dt, label = self._period_window(period, offset_int, now)
            range_start = start_dt.timestamp()
            range_end = end_dt.timestamp()
            if extra_docs:
                project_records, type_records, entry_records = self._combined_records(extra_docs)
                projects = {
                    p["id"]: p.get("name", "")
                    for p in project_records
                    if isinstance(p.get("id"), str)
                }
                types = {
                    t["id"]: t.get("name", "")
                    for t in type_records
                    if isinstance(t.get("id"), str)
                }
            else:
                projects, types = self._name_maps()
                entry_records = self.state["entries"]
            # Keep fractional intersections until each group has been
            # accumulated. Rounding each entry first loses time when several
            # short entries belong to the same project or task type.
            by_project: dict[str, float] = {}
            by_type: dict[tuple[str, str], float] = {}

            for entry in entry_records:
                if entry.get("deleted", False):
                    continue
                try:
                    e_start = float(entry.get("start_ts", 0.0))
                    e_end = float(entry.get("end_ts", 0.0))
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(e_start) or not math.isfinite(e_end):
                    continue
                seconds = min(e_end, range_end) - max(e_start, range_start)
                if seconds <= 0:
                    continue
                pid = entry.get("project_id", "")
                tid = entry.get("task_type_id", "")
                by_project[pid] = by_project.get(pid, 0.0) + seconds
                by_type[(pid, tid)] = by_type.get((pid, tid), 0.0) + seconds

            project_rows = [
                {
                    "project_id": pid,
                    "name": projects.get(pid) or "Unknown project",
                    "seconds": _round_seconds(seconds),
                }
                for pid, seconds in by_project.items()
            ]
            project_rows.sort(key=lambda row: (-row["seconds"], row["name"].casefold(), row["project_id"]))

            type_rows = [
                {
                    "project_id": pid,
                    "project_name": projects.get(pid) or "Unknown project",
                    "task_type_id": tid,
                    "task_type_name": types.get(tid) or "Unknown task type",
                    "seconds": _round_seconds(seconds),
                }
                for (pid, tid), seconds in by_type.items()
            ]
            type_rows.sort(
                key=lambda row: (
                    row["project_name"].casefold(),
                    -row["seconds"],
                    row["task_type_name"].casefold(),
                    row["task_type_id"],
                )
            )
            return {
                "period": period,
                "offset": offset_int,
                "label": label,
                "range_start": range_start,
                "range_end": range_end,
                # Round the actual grand total independently; summing already
                # rounded project rows can drift by a second per project.
                "total_seconds": _round_seconds(sum(by_project.values())),
                "by_project": project_rows,
                "by_type": type_rows,
            }

    # ------------------------------------------------------------------ backup / merge
    def export_backup(self, month: str | None = None) -> dict[str, Any]:
        """Export one UTC+0 monthly backup document for this device."""
        with self.lock:
            now = self.now()
            key = month or month_key(now)
            grouped = group_entries_by_month(self.state["entries"])
            return make_month_doc(
                device_id=self.state["device_id"],
                month=key,
                projects=self.state["projects"],
                task_types=self.state["task_types"],
                entries=grouped.get(key, []),
                generated_at=now,
                schema=SCHEMA_VERSION,
            )

    def export_backup_docs(self) -> dict[str, dict[str, Any]]:
        """Export one monthly document per UTC+0 month containing records.

        The current UTC month is always included so projects/task-types-only
        changes are backed up even when there are no entries yet.
        """
        with self.lock:
            now = self.now()
            grouped = group_entries_by_month(self.state["entries"])
            current = month_key(now)
            grouped.setdefault(current, [])
            docs: dict[str, dict[str, Any]] = {}
            for key in sorted(grouped):
                docs[key] = make_month_doc(
                    device_id=self.state["device_id"],
                    month=key,
                    projects=self.state["projects"],
                    task_types=self.state["task_types"],
                    entries=grouped[key],
                    generated_at=now,
                    schema=SCHEMA_VERSION,
                )
            return docs

    def merge_backup_docs(self, docs: list[dict[str, Any]]) -> bool:
        """Merge remote per-device documents. Newest updated_at wins per id."""
        with self.lock:
            changed = False
            for key in ("projects", "task_types", "entries"):
                local_items = self.state[key]
                index = {item.get("id"): i for i, item in enumerate(local_items) if isinstance(item, dict)}
                for doc in docs or []:
                    if not isinstance(doc, dict):
                        continue
                    incoming = doc.get(key)
                    if not isinstance(incoming, list):
                        continue
                    for record in incoming:
                        if not isinstance(record, dict):
                            continue
                        rec_id = record.get("id")
                        if not isinstance(rec_id, str) or not rec_id:
                            continue
                        local_index = index.get(rec_id)
                        if local_index is None:
                            local_items.append(copy.deepcopy(record))
                            index[rec_id] = len(local_items) - 1
                            changed = True
                            continue
                        local_record = local_items[local_index]
                        try:
                            incoming_updated = float(record.get("updated_at", 0.0))
                        except (TypeError, ValueError):
                            incoming_updated = 0.0
                        try:
                            local_updated = float(local_record.get("updated_at", 0.0))
                        except (TypeError, ValueError):
                            local_updated = 0.0
                        if incoming_updated > local_updated:
                            local_items[local_index] = copy.deepcopy(record)
                            changed = True
            if changed:
                now = self.now()
                self._commit_backup_change(now)
            return changed

    # ------------------------------------------------------------------ sync bookkeeping
    def mark_sync_success(self, pushed_version: int | None, *, pushed: bool, now: float) -> bool:
        """Record a successful sync. Returns True when more local work remains pending."""
        with self.lock:
            if pushed and pushed_version is not None and self.data_version == pushed_version:
                self.state["sync_pending"] = False
            self.state["last_sync_ts"] = float(now)
            self.state["last_sync_error"] = ""
            self._save_locked()
            return bool(self.state.get("sync_pending"))

    def mark_sync_error(self, message: str) -> None:
        with self.lock:
            self.state["last_sync_error"] = str(message)[:1000]
            self._save_locked()

    def set_repo(self, repo: dict[str, Any] | None, *, provider: str = "github") -> None:
        if provider not in ("github", "google_drive"):
            raise StoreError("Unknown cloud provider.")
        with self.lock:
            self.state[provider]["repo"] = copy.deepcopy(repo) if repo else None
            if repo:
                self.state["sync_pending"] = True
                self.state["last_sync_error"] = ""
            self._save_locked()

    def update_github_config(self, provider: str = "github", **fields: Any) -> None:
        if provider not in ("github", "google_drive"):
            raise StoreError("Unknown cloud provider.")
        with self.lock:
            for key in ("client_id", "login", "repo"):
                if key in fields:
                    self.state[provider][key] = copy.deepcopy(fields[key])
            self._save_locked()

    def set_cloud_provider(self, provider: str) -> None:
        if provider not in ("github", "google_drive"):
            raise StoreError("Choose GitHub or Google Drive.")
        with self.lock:
            self.state["cloud_provider"] = provider
            self.state["last_sync_error"] = ""
            self._save_locked()

    def set_week_start(self, day: Any) -> str:
        normalized = normalize_week_start(day, strict=True)
        with self.lock:
            self.state["week_start"] = normalized
            self._save_locked()
        return normalized

    def set_extension_enabled_attempted(self) -> None:
        with self.lock:
            self.state["extension_enabled_attempted"] = True
            self._save_locked()

    def format_stamp(self, ts: float) -> str:
        return _utc_stamp(ts, self.tz)
