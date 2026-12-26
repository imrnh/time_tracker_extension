"""Shared names and constants for the Time Tracker service."""

from __future__ import annotations

import os
from pathlib import Path

# ------------------------------------------------------------------ .env helpers
def read_dotenv(path: str | os.PathLike[str]) -> dict[str, str]:
    """Read simple KEY=VALUE entries from a .env file.

    Blank lines and ``#`` comments are ignored. Optional ``export `` prefixes
    and matching single/double quotes around values are supported. Missing or
    unreadable files simply return an empty mapping.
    """
    values: dict[str, str] = {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError:
        return values
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        else:
            # Allow an unquoted trailing comment.
            if " #" in value:
                value = value.split(" #", 1)[0].rstrip()
        values[key] = value
    return values


def _dotenv_candidates() -> list[Path]:
    here = Path(__file__).resolve()
    candidates: list[Path] = []
    # Installed package: /usr/lib/gnome-time-tracker/gnome_time_tracker/constants.py
    # -> /usr/lib/gnome-time-tracker/.env
    # Development source: repo/service/gnome_time_tracker/constants.py
    # -> repo/service/.env, then repo/.env.
    candidates.append(here.parent.parent / ".env")
    try:
        candidates.append(here.parents[2] / ".env")
    except IndexError:
        pass
    candidates.append(Path.cwd() / ".env")
    candidates.append(Path("/etc/gnome-time-tracker/.env"))
    unique: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate)
        if key not in seen:
            seen.add(key)
            unique.append(candidate)
    return unique


def get_env_value(key: str, default: str = "") -> str:
    """Read one value from the process env or the project/package .env."""
    env = os.environ.get(key)
    if env is not None and env.strip() != "":
        return env.strip()
    for candidate in _dotenv_candidates():
        values = read_dotenv(candidate)
        if key in values and values[key].strip() != "":
            return values[key].strip()
    return default


def get_app_name() -> str:
    return get_env_value("APP_NAME", "shell_time_tracker") or "shell_time_tracker"


APP_NAME = get_app_name()
USAGE_DATA_PATH = "usage_data"
USAGE_DATA_DEVICE_SUBDIR = "device"
BACKUP_PATH_PREFIX = f"{APP_NAME}/{USAGE_DATA_PATH}/{USAGE_DATA_DEVICE_SUBDIR}"
LEGACY_BACKUP_PATH_PREFIX = "data/devices"

BUS_NAME = "dev.gnometracker.TimeTracker"
OBJECT_PATH = "/dev/gnometracker/TimeTracker"
INTERFACE = "dev.gnometracker.TimeTracker"
EXTENSION_UUID = "gnome-shell-time-tracker@local"
KEYRING_LABEL = "GNOME Time Tracker GitHub tokens"
KEYRING_KIND = "github-tokens"
GOOGLE_KEYRING_LABEL = "GNOME Time Tracker Google Drive tokens"
GOOGLE_KEYRING_KIND = "google-drive-tokens"
DEFAULT_GITHUB_CLIENT_ID_FILE = "/etc/gnome-time-tracker/github-client-id"
GITHUB_CLIENT_ID_ENV = "GNOME_TIME_TRACKER_GITHUB_CLIENT_ID"
DATA_DIR_ENV = "GNOME_TIME_TRACKER_DATA_DIR"

DEFAULT_VERIFICATION_URI = "https://github.com/login/device"
GITHUB_API_BASE = "https://api.github.com"
GITHUB_OAUTH_BASE = "https://github.com"
GITHUB_API_VERSION = "2026-03-10"
DEFAULT_REPO_NAME = "gnome-time-tracker-data"

GOOGLE_OAUTH_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_DRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
GOOGLE_DRIVE_UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"
GOOGLE_DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.appdata"
GOOGLE_LOOPBACK_TIMEOUT = 600.0
GOOGLE_POLL_INTERVAL = 1.0

SCHEMA_VERSION = 1
MAX_NAME_LENGTH = 120
