# GNOME Time Tracker

A simple time tracker that lives in the GNOME top bar next to the system status icons. Built for Ubuntu 26.04 LTS with GNOME Shell 50 and Wayland.

Clicking the sand-timer icon opens a fixed 740×530 popup panel. Sessions are saved locally first and can be backed up to a private GitHub repository or a private Google Drive app-data folder.

## Features

- **Top bar:** sand-timer icon when stopped; live `MM:SS` clock while tracking.
- **Time Tracker mode:** task name, project, task type, and start now or an earlier time.
- **Timer mode:** countdown timer up to 7 days, shown in the panel and top bar.
- **Manual entries:** add, edit, and delete finished sessions.
- **Previous entries:** last 30 local calendar days, filter by project, click to reuse.
- **Dashboard:** daily, weekly, monthly, and yearly totals by project and task type, combined across all synced devices.
- **Custom week start:** any weekday, default Saturday.
- **Projects and task types:** create, rename, and archive without losing past entries.
- **Cloud backup:** private GitHub repository or private Google Drive app-data folder, with automatic sync and retry.
- **Monthly backups:** one file per device per UTC+0 month at `APP_NAME/usage_data/device/<device-id>_<YYYY-MM>.json`.
- **Backward compatibility:** old single-file backups are copied into the new monthly format without deleting old data.
- **Local data:** `~/.local/share/gnome-time-tracker/data.json`, with credentials and tokens in GNOME Keyring.

## Build and install

Requirements: Ubuntu 26.04, GNOME Shell 50, `make`, `dpkg-deb`, `gjs`, `node`, `python3-gi`, and `gnome-extensions`.

```bash
make test
make deb
sudo apt install ./dist/gnome-time-tracker_1.2_all.deb
```

The build creates:

```text
dist/gnome-time-tracker_1.2_all.deb
dist/gnome-shell-time-tracker@local.shell-extension.zip
```

After installing, **log out and log back in once**. Locking the screen or closing the Extensions window does not reload GNOME Shell. Then click the sand-timer icon in the top bar.

Verify the service and extension:

```bash
systemctl --user status gnome-time-tracker.service
gnome-extensions info gnome-shell-time-tracker@local
```

The service should show `active (running)` and the extension should show `State: ACTIVE`. If the service is not active:

```bash
journalctl --user -u gnome-time-tracker.service -b
```

Optional: bake a default GitHub Client ID into the package:

```bash
GITHUB_CLIENT_ID=Ov23li... make deb
```

Or put it in `config/github-client-id` before building.

## GitHub setup (once)

The app signs in through the browser, with no password or access key typed into the app. It uses a GitHub App and GitHub's device flow. You must register the GitHub App once and paste its public **Client ID** into Settings. The Client ID is not a secret, and GitHub does not use a Client Secret in this app.

1. On GitHub, open **Settings → Developer settings → GitHub Apps → New GitHub App**.
   Documentation: <https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app>
2. Set any name. For the homepage URL use `https://github.com/`. Set the callback URL to `https://github.com/login/device` if GitHub asks for one. Turn **Webhook → Active** off.
3. Enable **Device Flow**. Copy the **Client ID**. Ignore the Client Secret; the app never uses it.
4. Under **Repository permissions**, set:
   - **Contents**: Read and write
   - **Metadata**: Read-only (already required by GitHub)
   - **Repository creation**: Read and write (if this permission is listed)
5. Choose **Only on this account** and create the app.

Then in Time Tracker:

1. Open the top-bar panel → **Settings**.
2. Select **GitHub** as the backup provider.
3. Paste the **Client ID** and click **Connect GitHub**.
4. The code is copied to your clipboard and your browser opens at `github.com/login/device`. Sign in, enter the code, and approve.
5. Return to the panel. **Settings** now shows `Connected as @you`.
6. Enter a repository name (default `gnome-time-tracker-data`) and click **Create private repo**.

The app asks GitHub to create a new private data repository under your account, separate from the code repository. If a repository with that name already exists and the app can access it, it connects to it instead, which is how you restore an earlier backup created by this app.

If GitHub does not allow the app to create a personal repository, create a private empty data repository yourself, install the GitHub App on that repository in its GitHub settings, then enter the same repository name in Settings.

The default Client ID is stored in `/etc/gnome-time-tracker/github-client-id` inside the package. The service also reads `GNOME_TIME_TRACKER_GITHUB_CLIENT_ID` in development.

## Google Drive setup (optional)

1. In Google Cloud Console, create or select a project and enable the **Google Drive API**.
2. Configure the OAuth consent screen and add the `https://www.googleapis.com/auth/drive.appdata` scope.
3. Create an **OAuth client ID** of type **Desktop app**. No fixed callback URL is needed; Time Tracker opens a temporary loopback address in your browser.
4. In Time Tracker → **Settings**, select **Google Drive**, enter the Desktop app's **Client ID** and **Client secret**, and click **Connect Google Drive**.
5. Approve access in the browser. Return to the panel; it shows the connected Google account.

Backups are stored in Drive's private `appDataFolder`, under `APP_NAME/usage_data/device/`, as one JSON file per device and UTC+0 calendar month (`<device-id>_<YYYY-MM>.json`). They are not placed in your ordinary Drive folders. `APP_NAME` is read from `.env` (default `shell_time_tracker`). The OAuth client secret and tokens are kept in GNOME Keyring, not in `data.json`.

Use the **GitHub / Google Drive** toggle in Settings to choose the active backup destination. Only the selected provider performs automatic sync. Switching providers does not disconnect either account. A default Google Client ID can also be supplied with `GNOME_TIME_TRACKER_GOOGLE_CLIENT_ID`; the Client secret is still entered in Settings.

## Using the panel

- **Timer:** enter a task name, choose Project and Task Type, choose `Start from: Now` or an earlier date and time, then press the round play button. Click a past entry card to copy its details into the form.
- **Timer mode:** select Timer in Settings, enter a duration in minutes, and start the countdown. Cancel stops it without creating an entry.
- **Dashboard:** use the period tabs and arrows for Daily, Weekly, Monthly, and Yearly reports. Weeks start on the day chosen in Settings.
- **Projects:** create, rename, and remove Projects and Task Types. Removing hides them from pickers while keeping past entries in reports.
- **Settings:** choose Time Tracker or Timer mode, change the week start day, choose GitHub or Google Drive, connect through the browser, and view sync state, errors, manual sync, and disconnect controls.

## Backup details

Local data is saved first in `~/.local/share/gnome-time-tracker/data.json` with owner-only permissions. Backups upload after stopping a timer, adding/editing/deleting an entry, or changing projects and task types.

- **New backup layout:** `APP_NAME/usage_data/device/<device-id>_<YYYY-MM>.json` on GitHub or in Google Drive `appDataFolder`. `APP_NAME` comes from `.env` (default `shell_time_tracker`).
- **All-device aggregation:** files from all devices are downloaded and merged. Newest `updated_at` wins for the same record; deleted records stay as tombstones.
- **Legacy migration:** previous backups at `data/devices/<device-id>.json` on GitHub or `<device-id>.json` in Drive `appDataFolder` are split by UTC+0 month and copied into the new monthly files. Old files are left untouched.
- **Retries:** failed uploads stay in **Sync pending** and retry with backoff from 15 seconds up to 5 minutes. **Sync now** retries immediately. Failed uploads never block local tracking.
- **Security:** repos and app-data folders are private, but backups are not end-to-end encrypted. Do not use them for data that must be encrypted at rest.

## Development

```bash
make test
TT_SMOKE_CAPTURE=0 bash scripts/headless-smoke.sh
make clean
```

Run the service from source:

```bash
GNOME_TIME_TRACKER_DATA_DIR=/tmp/time-tracker-data PYTHONPATH=service python3 -m gnome_time_tracker
```

See `docs/CONTRACT.md` for the full D-Bus, snapshot, backup, and UI contract.
