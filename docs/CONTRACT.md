# Time Tracker — implementation contract

This file is the shared contract between the GNOME Shell extension and the background service.

## Names

- Extension UUID: `gnome-shell-time-tracker@local`
- D-Bus bus name: `dev.gnometracker.TimeTracker`
- D-Bus object path: `/dev/gnometracker/TimeTracker`
- D-Bus interface: `dev.gnometracker.TimeTracker`
- Package name: `gnome-time-tracker`
- Service command: `/usr/bin/gnome-time-tracker-service`
- Data directory: `$XDG_DATA_HOME/gnome-time-tracker` or `~/.local/share/gnome-time-tracker`
- State file: `data.json` inside the data directory (mode 0600, atomic replace)
- Service import root: `/usr/lib/gnome-time-tracker`, package `gnome_time_tracker`
- Development run: `PYTHONPATH=service python3 -m gnome_time_tracker`

## D-Bus methods

Every method returns one JSON string with signature `s`.
Mutations return `{"ok": true, "snapshot": <Snapshot>}` or `{"ok": false, "error": "<message>"}`.

| Method | Input signature | Arguments |
|---|---|---|
| `GetSnapshot` | `()` | none |
| `GetEntries` | `(s)` | project_id (`""` means all projects; last 30 local days in both modes) |
| `GetDashboard` | `(si)` | period (`day`/`week`/`month`/`year`), offset (0 = current, -1 = previous) |
| `StartTimer` | `(sssd)` | task_name, project_id, task_type_id, start_ts (0 means now) |
| `StopTimer` | `()` | none |
| `SetMode` | `(s)` | mode (`time_tracker`/`timer`; blocked while either is running) |
| `StartCountdown` | `(d)` | positive duration in seconds, maximum 7 days; selects Timer mode |
| `CancelCountdown` | `()` | cancel without creating an entry |
| `AddManualEntry` | `(sssdd)` | task_name, project_id, task_type_id, start_ts, end_ts |
| `UpdateEntry` | `(ssssdd)` | entry_id, task_name, project_id, task_type_id, start_ts, end_ts |
| `DeleteEntry` | `(s)` | entry_id |
| `AddProject` | `(s)` | name |
| `RenameProject` | `(ss)` | project_id, name |
| `DeleteProject` | `(s)` | project_id |
| `AddTaskType` | `(ss)` | project_id, name |
| `RenameTaskType` | `(ss)` | task_type_id, name |
| `DeleteTaskType` | `(s)` | task_type_id |
| `SetCloudProvider` | `(s)` | provider (`github`/`google_drive`) |
| `SetWeekStart` | `(s)` | week start day (`monday` … `sunday`; default `saturday`) |
| `StartCloudLogin` | `(sss)` | provider, client_id, client_secret (required only for Google) |
| `CancelCloudLogin` | `(s)` | provider |
| `DisconnectCloud` | `(s)` | provider |
| `StartGitHubLogin` | `(s)` | legacy GitHub-only client_id |
| `CancelGitHubLogin` | `()` | legacy GitHub-only cancel |
| `CreateOrConnectRepo` | `(s)` | GitHub repo_name |
| `SyncNow` | `()` | sync the selected provider |
| `DisconnectGitHub` | `()` | legacy GitHub-only disconnect |

Signal: `StateChanged()` with no arguments. Emit it after every data mutation and after any change in snapshot-visible sync/login/repo state. Cloud login, repository setup, and `SyncNow` return quickly and do network work on provider worker threads. Only the selected provider performs automatic backup sync.

## Snapshot JSON

```json
{
  "version": 1,
  "now": 1734688000.0,
  "active": null,
  "mode": "time_tracker | timer",
  "countdown": null,
  "projects": [
    {
      "id": "uuid",
      "name": "Thesis",
      "task_types": [{"id": "uuid", "name": "Writing"}]
    }
  ],
  "sync": {
    "state": "not_connected | pending | synced",
    "label": "Not connected | Sync pending | Synced",
    "detail": ""
  },
  "cloud_provider": "github | google_drive",
  "cloud": {"provider": "github", "connected": false},
  "google_drive": {"provider": "google_drive", "connected": false},
  "github": {
    "provider": "github",
    "connected": false,
    "login": "",
    "login_status": "idle | starting | awaiting | connected | error",
    "user_code": "",
    "verification_uri": "https://github.com/login/device",
    "login_error": "",
    "repo": null,
    "repo_setup_status": "idle | working | error",
    "repo_setup_error": "",
    "client_id": "",
    "default_client_id": ""
  },
  "settings": {
    "cloud_provider": "github | google_drive",
    "week_start": "monday | tuesday | wednesday | thursday | friday | saturday | sunday"
  }
}
```

- `active`: `null` or `{"project_id": "...", "task_type_id": "...", "task_name": "...", "start_ts": 1734680000.0}`.
- `mode`: `time_tracker` (default) or `timer`. `countdown`: `null` or `{"duration_ts": 3600.0, "started_ts": 1734680000.0, "end_ts": 1734683600.0}`. The service expires it at `end_ts` using its own GLib timeout, even when the popup is closed.
- `projects`: active projects only, sorted by name (case-insensitive), each with active task types sorted by name.
- `cloud` is the active provider config; `github` and `google_drive` retain each provider's config. Provider configs never contain OAuth client secrets or tokens.
- `github.repo`: `null` or `{"owner": "...", "name": "...", "full_name": "owner/name", "branch": "main"}`. Google uses `{"name": "Time Tracker app data", "full_name": "Google Drive · App Data", "branch": "appDataFolder"}`.
- `github.client_id`: saved client id; `default_client_id`: optional value from `/etc/gnome-time-tracker/github-client-id` or `GNOME_TIME_TRACKER_GITHUB_CLIENT_ID`. Google's optional default comes from `GNOME_TIME_TRACKER_GOOGLE_CLIENT_ID`.
- `settings.week_start`: configured week start day, default `saturday`. Changing it only affects weekly dashboard grouping; existing entries are never modified.
- `sync.state`: `not_connected` when the selected provider login is missing or no destination is connected. `pending` while changes wait for upload, while syncing, or after a failed upload (footer still says "Sync pending"). `synced` only after a successful upload with no newer local changes. `sync.detail` holds the last error, if any.
- `login_status`: `connected` when credentials exist. On startup with an unrecoverable token, `error` with a useful `login_error`.
- After a successful login and before a repo is connected, `connected` is true and `login_status` is `connected`; sync stays `not_connected`.

## Entries JSON (`GetEntries`)

```json
{
  "ok": true,
  "entries": [
    {
      "id": "uuid",
      "project_id": "uuid",
      "project_name": "Thesis",
      "task_type_id": "uuid",
      "task_type_name": "Writing",
      "task_name": "Chapter 2",
      "start_ts": 1734680000.0,
      "end_ts": 1734683600.0,
      "duration": 3600.0,
      "source": "timer | manual"
    }
  ]
}
```

Only non-deleted entries in the selected project, or all projects when project_id is empty, newest first (end_ts desc, then start_ts desc). Both modes include only entries starting from local midnight 29 days before today through now (with the normal 2-second future tolerance). Include entries whose project or task type was archived later. Unknown names fall back to "Unknown project" / "Unknown task type".

## Dashboard JSON (`GetDashboard`)

```json
{
  "ok": true,
  "report": {
    "period": "week",
    "offset": 0,
    "label": "Dec 14 – Dec 20, 2026",
    "range_start": 1734134400.0,
    "range_end": 1734739200.0,
    "total_seconds": 5400,
    "by_project": [{"project_id": "uuid", "name": "Thesis", "seconds": 3600}],
    "by_type": [
      {"project_id": "uuid", "project_name": "Thesis", "task_type_id": "uuid", "task_type_name": "Writing", "seconds": 1800}
    ]
  }
}
```

- Periods use local time. Day = local midnight to next midnight. Week = configured week start day 00:00 to the next configured weekday (default Saturday). Month/year = calendar boundaries.
- Dashboard reports combine local state with merged backup records from all devices; each record id is counted once and newest `updated_at` wins. Yearly reports span all monthly backup documents, while shorter periods need only the months overlapping their range; backup file months themselves are always UTC+0.
- `offset` shifts the period by whole calendar periods (0 = current). Negative = older, positive = newer.
- Sessions that cross a boundary count only the seconds inside the period. Longer entries can cross days, weeks, months, or years.
- Group seconds by intersection, round totals to whole seconds. Sort `by_project` descending by seconds. Sort `by_type` by project name then seconds descending.
- `label`: day `"Sun, Dec 20, 2026"`; week `"Dec 14 – Dec 20, 2026"` or `"Dec 29, 2025 – Jan 4, 2026"`; month `"December 2026"`; year `"2026"`.

## Data rules

- Project = category. Task type always belongs to exactly one project. Task name is free text.
- Trim names. Reject empty names and names over 120 characters. Duplicate active project names are rejected case-insensitively. Duplicate active task type names inside one project are rejected case-insensitively. Same name in different projects is allowed.
- Records have `id` (UUID4 string), `created_at`, `updated_at` (epoch seconds float) and optional `deleted` boolean (tombstone). Projects, task types, and entries are never physically removed.
- Deleting a project also tombstones its active task types. Reject deleting a project or task type that the running timer uses.
- StartTimer: reject if a timer is already running. `start_ts` defaults to now when 0; reject future starts (allow 2 seconds of clock slack). Timer session ends at Stop with `end_ts = max(now, start_ts + 1)`.
- Countdown is separate from tracked entries and backups. StartCountdown validates a positive duration up to 7 days, rejects concurrent active/countdown state, stores absolute start/end timestamps, and selects Timer mode only after successful validation. CancelCountdown clears it without creating an entry. Mode changes are rejected while either is running.
- Manual/Update entries: task name, project, task type (must be active and belong to the project), start < end, end no later than now + 2 seconds.
- UpdateEntry keeps `source`; DeleteEntry tombstones the entry.
- Active timer is stored in local state but is not exported until it stops.
- All active-task lookups in pickers use active records. Archived records stay available for old entries and reports.

## Backup and merging

- Backup document (exported per device and UTC+0 calendar month):
  ```json
  {
    "schema": 1,
    "device_id": "uuid",
    "month": "2026-12",
    "generated_at": 1734688000.0,
    "projects": [],
    "task_types": [],
    "entries": []
  }
  ```
  Entries belong to the month of their start timestamp in UTC+0. Projects and task types are included in each month document. Arrays include tombstones. `active` is never exported.
- Remote path: `APP_NAME/usage_data/device/<device_id>_<YYYY-MM>.json` on the GitHub repo default branch, or the same path under Google Drive `appDataFolder`. `APP_NAME` is read from `.env` (default `shell_time_tracker`, expected `shell_time_tracker`). Each device writes only its own monthly files.
- Backward compatibility: legacy `data/devices/<device_id>.json` on GitHub and `<device_id>.json` in the Drive `appDataFolder` are detected, split by UTC+0 month, and copied into the new monthly files when a target file does not exist yet. Original legacy files are retained, never deleted or overwritten.
- Pull all other device files (optionally filtered to requested UTC+0 months), merge records by `id`, newest `updated_at` wins (ties keep local). Merge also removes no records. A merge that changes local state sets sync pending and triggers a push of the merged snapshot.
- Local state persists: schema, device_id, projects, task_types, entries, active, mode, countdown, cloud_provider, week_start, github and google_drive (client_id, login, repo), sync_pending, last_sync_ts, last_sync_error, extension_enabled_attempted. Countdown and active timer are excluded from backup exports.
- Tokens and the Google OAuth client secret live only in separate GNOME Keyring (libsecret) provider entries, never in `data.json` or backups.

## GitHub sign-in and repository

- GitHub App + OAuth device flow. Public client ID only; no client secret and no backend server.
- Start: POST `https://github.com/login/device/code` with `client_id`; response has `device_code`, `user_code`, `verification_uri`, `expires_in`, `interval`.
- Poll: POST `https://github.com/login/oauth/access_token` form fields `client_id`, `device_code`, `grant_type=urn:ietf:params:oauth:grant-type:device_code`. Handle `authorization_pending`, `slow_down`, `expired_token`/`token_expired`, `access_denied`, `device_flow_disabled`, `incorrect_client_credentials`.
- On success store `access_token`, `refresh_token`, `expires_at`, `refresh_expires_at` in keyring; fetch `GET /user` for login. Refresh via `grant_type=refresh_token` with client_id and refresh_token only (allowed for device-flow tokens).
- Browser opens `verification_uri`; user enters code and approves. The panel shows the code and a working "Open browser" button.
- Create or connect repo: `POST /user/repos` JSON `{"name": repo_name, "private": true, "auto_init": true, "description": "Time Tracker backup data"}`. On 422 (name exists), try `GET /repos/{login}/{repo_name}` and connect it if accessible. Other errors show a useful message.
- Permissions requested by the GitHub App: Contents read/write, Metadata read, Repository creation write. The app needs no other permissions.
- Sync worker: one background thread performs all network calls. On sync: refresh token if needed, pull other device files, merge, push when pending, update state. Retry failed uploads with backoff (15s doubling to 300s max). Never force push. A mutation wakes the worker; only one sync runs at a time. `SyncNow` resets retry delay. `DisconnectGitHub` clears keyring tokens and repo/login state, keeps local data and client_id.
- `CreateOrConnectRepo` and `StartGitHubLogin` report progress through `login_status`, `repo_setup_status`, and `StateChanged`.
- The service tries once after login (with retries for a short time) to enable the extension through `org.gnome.Shell.Extensions.EnableExtension`; it remembers success in `extension_enabled_attempted` and does not force it on again later.

## Google Drive sign-in and backup

- Google OAuth Desktop app + loopback browser flow. Time Tracker starts a random-port `127.0.0.1` callback server with a random anti-CSRF state and opens the Google consent URL automatically. Scope is `https://www.googleapis.com/auth/drive.appdata`; no authorization code is typed into the panel.
- The callback exchanges the code at `https://oauth2.googleapis.com/token`. Access/refresh tokens and the OAuth client ID/secret are stored in the Google-specific keyring entry. Refresh uses `grant_type=refresh_token`.
- Drive files use v3 `files` endpoints. Ensure `APP_NAME/usage_data/device` folders exist (creating missing folders) in `appDataFolder`; list/download other devices' monthly JSON files there, create with multipart metadata+media upload, and update with `PATCH ?uploadType=media` at `https://www.googleapis.com/upload/drive/v3`. Legacy top-level `<device_id>.json` files are migrated by copying into monthly files as described above.
- Google login automatically selects the app-data destination; there is no repository creation step. `DisconnectCloud('google_drive')` clears its keyring entry and login/repo state while preserving local data.

## Extension UX

No normal application window. Everything lives in a `PanelMenu.Button` popup attached below the top-bar indicator near the system status area.

- Top bar: custom symbolic sand-timer icon when stopped. In Time Tracker mode, replace it with elapsed `MM:SS` from `active.start_ts`; in Timer mode with a countdown, show remaining `MM:SS` from `countdown.end_ts` (minutes are not wrapped at 60). Clicking toggles the panel. Use a 250–500 ms timeout.
- Panel: fixed 740×530 px, no title bar, cannot move or resize, native popup menu background/arrow. Closes on outside click or Escape. Native Quick Settings look with rounded content card.
- Always-visible top menu: `Timer`, `Manual Entry`, `Dashboard`, `Projects`, `Settings`. Small borderless menu buttons use subtle hover backgrounds and accent-colored text for the selection. Tabs switch pages within the same panel. No sidebar.
- Footer, bottom right: colored dot plus `Synced` / `Sync pending` / `Not connected`; darker detail appears in Settings.
- Timer page:
  - Time Tracker mode (default): Idle row 1 shows the Task Name entry with the round 44px accent play button beside it; row 2 shows Project, Task Type, and `Start from: Now` selectors together. Play icon has no text. Disabled until valid. The tracking form area has a larger gap before the Previous entries area, with the history divider and title spaced apart.
  - Timer mode: a simple duration-in-minutes setup and Start countdown button. Running shows a large remaining `MM:SS`, `Time remaining`, and Cancel. History and the tracking form are hidden; returning to Time Tracker mode restores them.
  - Project dropdown lists active projects; at the bottom, below a divider, a muted non-selectable note: `To create or edit projects, go to Projects.` Task Type dropdown lists only types under the selected project, then note `To create or edit task types, go to Projects.` Changing project clears task type. Empty states send the user to Projects.
  - Start from: `Now` or an earlier date/time. Custom date uses `YYYY-MM-DD` and time uses `HH:MM` (24h), validated, no future times. Resets to Now after a start.
  - Running: running card with project, task type, task name, live `MM:SS`, square stop icon button. Start form is hidden. Stopping refreshes entries and sync.
  - Previous entries panel below the form: compact scrollable cards without a table header. A right-aligned toggle selects the form's project or `All projects`; it follows project changes unless All projects is explicitly selected. Both modes show only the last 30 local days, grouped by local-day headings and newest first. Each card shows the task name on the first line, then project | task type, start–end, and duration on the second line. Clicking the card body copies task name/project/task type into the start form and selects Start from Now; archived projects/types cannot be reused. Edit/delete are sibling buttons and retain their existing dialogs.
  - Dropdowns: in-panel anchored popup lists with divider + note, scrollable when long. Do not use nested `PopupMenu` grabs that close the parent panel.
- Manual Entry page: same task/project/type fields. Mode selector `Start & end` or `Duration`. Start & end: date, start time, end time. Duration: date, start time, minutes. Validate and call `AddManualEntry`. Clear form on success; show inline error on failure.
- Dashboard page: period tabs `Daily` / `Weekly` / `Monthly` / `Yearly`, previous/next arrows and label. `GetDashboard(period, offset)`. Show total time; horizontal bars for each project; horizontal bars for each task type grouped/labelled with project; accessible empty state. Fetch fresh data when opened or when data changes while visible.
- Projects page: two columns. Left: Projects list with new-project entry + button, select, rename, remove. Right: Task Types for selected project with new-type entry + button, rename, remove. Removing asks for confirmation. Removing hides from pickers, history stays. Refresh snapshot after each action.
- Settings page:
  - **Time Tracker / Timer** mode toggle. Time Tracker is the default; Timer enables the countdown page. Switching is blocked while a tracker or countdown is running.
  - **Week starts on** dropdown (`Monday` … `Sunday`); default `Saturday`. Calls `SetWeekStart` and immediately refreshes the snapshot without changing existing entries.
  - GitHub / Google Drive provider toggle selects the active backup destination without disconnecting either provider.
  - GitHub: client ID entry, device-flow code, "Copy code", and "Open browser". Connected GitHub shows `@login` and private repository setup/sync controls.
  - Google Drive: OAuth Client ID and password-masked Client secret, automatic browser consent opening, connected email/name, private app-data explanation, and "Sync now". No repository setup UI.
  - Both providers show sync state/error detail and provider-specific disconnect confirmation. Client IDs are saved; OAuth secrets/tokens are never logged or returned in snapshots.
- Theme: detect `org.gnome.desktop.interface` `color-scheme` (prefer-dark) and `accent-color`; add CSS classes on the root widget. Update when settings change. Native menu surface supplies the base background/text; custom entries/cards/buttons adapt.
- Service unavailable: panel shows a clear inline error and retries; top-bar icon still shows and toggles.
- All async D-Bus callbacks check that the indicator still exists before touching widgets. Clean up every timeout, signal subscription, and widget in `destroy`/`disable`.
