"""Google Drive OAuth (loopback) authentication and appDataFolder backup transport.

This module mirrors the high-level interface that CloudSync expects from
GitHubClient so the cloud worker can be generalized over providers:

- ``configure(client_id, client_secret)`` before ``start_device_flow``.
- Google OAuth installed-app loopback flow: a local 127.0.0.1 HTTP callback
  server with a random port and random state. The user completes sign-in in
  the system browser; the authorization code arrives at the loopback server.
- Backups live in the Drive private ``appDataFolder`` (scope
  ``drive.appdata``) under the folder path ``APP_NAME/usage_data/device`` as
  monthly files named ``<device_id>_<YYYY-MM>.json`` grouped by UTC+0.

The OAuth client ID/secret are kept in the keyring token record and are never
returned in snapshots or written to the local data file.
"""

from __future__ import annotations

import json
import secrets
import threading
import time
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .backup import (
    legacy_device_id,
    month_key,
    monthly_filename,
    parse_monthly_filename,
    split_legacy_doc,
    valid_month_key,
)
from .constants import (
    BACKUP_PATH_PREFIX,
    GOOGLE_DRIVE_API_BASE,
    GOOGLE_DRIVE_SCOPE,
    GOOGLE_DRIVE_UPLOAD_BASE,
    GOOGLE_LOOPBACK_TIMEOUT,
    GOOGLE_OAUTH_AUTH_URL,
    GOOGLE_OAUTH_TOKEN_URL,
    GOOGLE_POLL_INTERVAL,
)
from .github import (
    AuthError,
    DeviceFlowError,
    GitHubApiError,
    GitHubError,
    HttpResponse,
    UrllibTransport,
    _parse_payload,
)
from .tokens import TokenStoreError

_USER_AGENT = "gnome-time-tracker/0.1"


def _google_tokens_from_payload(
    payload: dict[str, Any],
    now: float,
    previous_refresh: str = "",
) -> dict[str, Any]:
    """Normalize a Google token endpoint payload into our token record shape."""
    access = payload.get("access_token")
    if not isinstance(access, str) or not access:
        raise GitHubError("Google did not return an access token.")
    refresh = payload.get("refresh_token")
    if not isinstance(refresh, str) or not refresh:
        # Google does not rotate refresh tokens on refresh; keep the old one.
        refresh = previous_refresh
    expires_in = payload.get("expires_in")
    access_expires = 0.0
    if expires_in not in (None, ""):
        try:
            access_expires = now + float(expires_in)
        except (TypeError, ValueError):
            access_expires = 0.0
    return {
        "access_token": access,
        "refresh_token": refresh or "",
        "expires_at": access_expires,
        "access_expires_at": access_expires,
        # Google refresh tokens do not expire on their own.
        "refresh_expires_at": 0.0 if refresh else 0.0,
    }


class _LoopbackFlow:
    """State for one running OAuth loopback sign-in."""

    def __init__(self, state: str, redirect_uri: str, expires_at: float) -> None:
        self.state = state
        self.redirect_uri = redirect_uri
        self.expires_at = expires_at
        self.lock = threading.Lock()
        self.result: dict[str, str] | None = None
        self.error = ""
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None

    def set_result(self, params: dict[str, str]) -> None:
        with self.lock:
            if self.result is None and not self.error:
                if params.get("error"):
                    self.error = params["error"]
                else:
                    self.result = params

    def get_result(self) -> tuple[dict[str, str] | None, str]:
        with self.lock:
            return self.result, self.error

    def cleanup(self) -> None:
        server = self.server
        thread = self.thread
        self.server = None
        self.thread = None
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)


def _make_loopback_handler(flow: _LoopbackFlow) -> type[BaseHTTPRequestHandler]:
    class LoopbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server API
            parsed = urllib.parse.urlparse(self.path)
            params = {
                key: values[-1]
                for key, values in urllib.parse.parse_qs(parsed.query).items()
            }
            if params.get("state") != flow.state:
                self.send_response(400)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(b"Invalid sign-in state.")
                return
            flow.set_result(params)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(
                b"<html><body><h1>Sign-in complete</h1>"
                b"<p>You can close this tab and return to Time Tracker.</p>"
                b"</body></html>"
            )

        def log_message(self, _format: str, *args: Any) -> None:
            return

    return LoopbackHandler


class GoogleDriveClient:
    """Thin Google Drive v3 + OAuth loopback client.

    Only the cloud worker thread should call network methods. Token refresh is
    done transparently by :meth:`ensure_access_token` and on a 401 response.
    """

    def __init__(
        self,
        token_store: Any,
        transport: Any | None = None,
        *,
        clock=time.time,
    ) -> None:
        self.token_store = token_store
        self.transport = transport or UrllibTransport()
        self.clock = clock
        self.tokens: dict[str, Any] | None = None
        self._client_id = ""
        self._client_secret = ""
        self._flow: _LoopbackFlow | None = None

    # ------------------------------------------------------------------ configuration
    def configure(self, client_id: str, client_secret: str) -> None:
        """Set the OAuth client credentials before starting the sign-in.

        The credentials are kept in the keyring token record (merged into an
        existing record when one exists) and are never returned to callers.
        """
        cid = client_id.strip() if isinstance(client_id, str) else ""
        secret = client_secret.strip() if isinstance(client_secret, str) else ""
        if not cid or not secret:
            raise GitHubError("Enter the Google OAuth Client ID and Client secret first.")
        self._client_id = cid
        self._client_secret = secret
        try:
            record = self.token_store.load()
        except TokenStoreError as exc:
            raise AuthError(str(exc)) from exc
        if isinstance(record, dict):
            record = dict(record)
            record["client_id"] = cid
            record["client_secret"] = secret
            try:
                self.token_store.save(record)
            except TokenStoreError as exc:
                raise AuthError(str(exc)) from exc
            self.tokens = record

    # ------------------------------------------------------------------ tokens
    def load_tokens(self) -> dict[str, Any] | None:
        try:
            loaded = self.token_store.load()
        except TokenStoreError as exc:
            raise AuthError(str(exc)) from exc
        if isinstance(loaded, dict):
            if not self._client_id and loaded.get("client_id"):
                self._client_id = str(loaded["client_id"])
            if not self._client_secret and loaded.get("client_secret"):
                self._client_secret = str(loaded["client_secret"])
        if isinstance(loaded, dict) and loaded.get("access_token"):
            self.tokens = dict(loaded)
        else:
            self.tokens = None
        return self.tokens

    def set_tokens(self, tokens: dict[str, Any] | None) -> None:
        self.tokens = dict(tokens) if tokens else None

    def clear_tokens(self) -> None:
        self._cancel_flow()
        self.tokens = None
        try:
            self.token_store.clear()
        except TokenStoreError as exc:
            raise AuthError(str(exc)) from exc

    def _save_tokens(self, tokens: dict[str, Any]) -> None:
        self.tokens = dict(tokens)
        try:
            self.token_store.save(self.tokens)
        except TokenStoreError as exc:
            raise AuthError(str(exc)) from exc

    def _refresh_token_usable(self) -> bool:
        if not self.tokens or not self.tokens.get("refresh_token"):
            return False
        expires = float(self.tokens.get("refresh_expires_at") or 0.0)
        return expires <= 0.0 or self.clock() < expires

    def _access_expires_at(self) -> float:
        if not self.tokens:
            return 0.0
        value = self.tokens.get("expires_at")
        if value is None:
            value = self.tokens.get("access_expires_at")
        try:
            return float(value or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def credentials_usable(self) -> bool:
        """True when an access token is valid now or can be refreshed."""
        if not self.tokens or not self.tokens.get("access_token"):
            return False
        access_expires = self._access_expires_at()
        if access_expires <= 0.0 or self.clock() < access_expires - 30.0:
            return True
        return self._refresh_token_usable()

    def _resolve_client_credentials(self, client_id: str) -> tuple[str, str]:
        cid = (client_id or "").strip() or self._client_id
        if not cid and self.tokens:
            cid = str(self.tokens.get("client_id") or "")
        secret = self._client_secret
        if not secret and self.tokens:
            secret = str(self.tokens.get("client_secret") or "")
        if not cid:
            raise AuthError("Google OAuth Client ID is missing. Connect Google Drive again.")
        if not secret:
            raise AuthError(
                "Google OAuth Client secret is missing. Call configure() with the "
                "Client ID and secret, then connect Google Drive again."
            )
        return cid, secret

    def ensure_access_token(self, client_id: str, *, force_refresh: bool = False) -> str:
        if not self.tokens or not self.tokens.get("access_token"):
            raise AuthError("Not signed in to Google Drive.")
        access_expires = self._access_expires_at()
        needs_refresh = force_refresh or (
            access_expires > 0.0 and self.clock() >= access_expires - 60.0
        )
        if not needs_refresh:
            return str(self.tokens["access_token"])
        if not self._refresh_token_usable():
            raise AuthError("Google Drive sign-in has expired. Connect Google Drive again.")
        cid, secret = self._resolve_client_credentials(client_id)
        self.refresh_tokens(cid, secret)
        return str(self.tokens["access_token"])

    # ------------------------------------------------------------------ OAuth helpers
    def _token_request(self, fields: dict[str, Any]) -> dict[str, Any]:
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": _USER_AGENT,
        }
        data = urllib.parse.urlencode(fields).encode("utf-8")
        try:
            response = self.transport.request(
                "POST", GOOGLE_OAUTH_TOKEN_URL, headers=headers, data=data, timeout=20.0
            )
        except (OSError, TimeoutError) as exc:
            raise GitHubError("Cannot reach Google. Check your internet connection.") from exc
        except Exception as exc:
            raise GitHubError(f"Cannot reach Google: {exc}") from exc
        payload = _parse_payload(response.body)
        if response.status >= 400 or not isinstance(payload, dict):
            desc = ""
            code = ""
            if isinstance(payload, dict):
                code = str(payload.get("error") or "")
                desc = str(payload.get("error_description") or code)
            if not desc:
                desc = f"Google returned HTTP {response.status}."
            err = GitHubError(desc)
            err.code = code or f"http_{response.status}"  # type: ignore[attr-defined]
            raise err
        if payload.get("error"):
            code = str(payload.get("error"))
            desc = str(payload.get("error_description") or code)
            err = GitHubError(desc)
            err.code = code  # type: ignore[attr-defined]
            raise err
        return payload

    # ------------------------------------------------------------------ loopback flow
    def _cancel_flow(self) -> None:
        flow = self._flow
        self._flow = None
        if flow is not None:
            flow.cleanup()

    def cancel_login(self) -> None:
        """Stop the loopback callback server without clearing saved tokens."""
        self._cancel_flow()

    def start_device_flow(self, client_id: str) -> dict[str, Any]:
        """Start the Google OAuth loopback flow.

        Returns the same shape as the GitHub device flow so CloudSync can
        drive it generically. ``user_code`` is empty because this is a
        loopback browser flow; ``device_code`` carries the anti-CSRF state.
        """
        self._cancel_flow()
        cid, secret = self._resolve_client_credentials(client_id)
        self._client_id = cid
        self._client_secret = secret

        state = secrets.token_urlsafe(24)
        flow = _LoopbackFlow(state, "", self.clock() + GOOGLE_LOOPBACK_TIMEOUT)
        try:
            server = ThreadingHTTPServer(("127.0.0.1", 0), _make_loopback_handler(flow))
        except OSError as exc:
            raise GitHubError(f"Cannot start the local sign-in server: {exc}") from exc
        server.daemon_threads = True
        port = server.server_address[1]
        redirect_uri = f"http://127.0.0.1:{port}/"
        flow.redirect_uri = redirect_uri
        flow.server = server
        thread = threading.Thread(
            target=server.serve_forever,
            name="gnome-time-tracker-google-oauth",
            daemon=True,
        )
        flow.thread = thread
        self._flow = flow
        thread.start()

        query = urllib.parse.urlencode(
            {
                "client_id": cid,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": GOOGLE_DRIVE_SCOPE,
                "access_type": "offline",
                "prompt": "consent",
                "state": state,
            }
        )
        return {
            "device_code": state,
            "user_code": "",
            "verification_uri": f"{GOOGLE_OAUTH_AUTH_URL}?{query}",
            "expires_in": int(GOOGLE_LOOPBACK_TIMEOUT),
            "interval": GOOGLE_POLL_INTERVAL,
        }

    def poll_device_flow(self, client_id: str, device_code: str) -> dict[str, Any]:
        """Poll once. Raises DeviceFlowError('authorization_pending') until the
        browser callback arrives at the loopback server."""
        flow = self._flow
        if flow is None or flow.state != device_code:
            raise DeviceFlowError(
                "authorization_pending",
                "Waiting for you to approve the sign-in in the browser.",
            )
        result, error = flow.get_result()
        if error:
            self._cancel_flow()
            messages = {
                "access_denied": "Google Drive sign-in was cancelled.",
            }
            raise DeviceFlowError(error, messages.get(error) or f"Google sign-in failed: {error}.")
        if result is None:
            if self.clock() > flow.expires_at:
                self._cancel_flow()
                raise DeviceFlowError(
                    "expired_token", "The sign-in session expired. Start again."
                )
            raise DeviceFlowError(
                "authorization_pending",
                "Waiting for you to approve the sign-in in the browser.",
            )

        code = result.get("code") or ""
        redirect_uri = flow.redirect_uri
        self._cancel_flow()
        if not code:
            raise DeviceFlowError(
                "unknown_error", "Google did not return an authorization code."
            )
        cid, secret = self._resolve_client_credentials(client_id)
        payload = self._token_request(
            {
                "code": code,
                "client_id": cid,
                "client_secret": secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            }
        )
        tokens = _google_tokens_from_payload(payload, self.clock())
        # Keep the OAuth client credentials in the token record.
        tokens["client_id"] = cid
        tokens["client_secret"] = secret
        self._save_tokens(tokens)
        return tokens

    def refresh_tokens(self, client_id: str, client_secret: str = "") -> dict[str, Any]:
        if not self.tokens:
            raise AuthError("Not signed in to Google Drive.")
        refresh_token = self.tokens.get("refresh_token")
        if not refresh_token or not self._refresh_token_usable():
            raise AuthError("Google Drive sign-in has expired. Connect Google Drive again.")
        cid, secret = self._resolve_client_credentials(client_id)
        if client_secret:
            secret = client_secret
        try:
            payload = self._token_request(
                {
                    "client_id": cid,
                    "client_secret": secret,
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                }
            )
        except GitHubError as exc:
            code = str(getattr(exc, "code", "") or "")
            if code in ("invalid_grant", "invalid_request", "unauthorized_client"):
                raise AuthError(
                    "Google Drive sign-in has expired. Connect Google Drive again."
                ) from exc
            raise
        tokens = _google_tokens_from_payload(
            payload, self.clock(), previous_refresh=str(refresh_token)
        )
        tokens["client_id"] = cid
        tokens["client_secret"] = secret
        self._save_tokens(tokens)
        return tokens

    # ------------------------------------------------------------------ API helpers
    def _api_request(
        self,
        method: str,
        path_or_url: str,
        *,
        client_id: str,
        data: bytes | None = None,
        content_type: str | None = None,
        expected_status: tuple[int, ...] = (200,),
        retry_auth: bool = True,
    ) -> tuple[int, Any]:
        token = self.ensure_access_token(client_id)
        url = path_or_url if path_or_url.startswith("http") else f"{GOOGLE_DRIVE_API_BASE}{path_or_url}"
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": _USER_AGENT,
        }
        if content_type:
            headers["Content-Type"] = content_type
        try:
            response = self.transport.request(method, url, headers=headers, data=data, timeout=25.0)
        except (OSError, TimeoutError) as exc:
            raise GitHubError("Cannot reach Google Drive. Check your internet connection.") from exc
        except Exception as exc:
            raise GitHubError(f"Cannot reach Google Drive: {exc}") from exc

        if response.status == 401 and retry_auth and self.tokens:
            # Try one refresh and one retry.
            self.ensure_access_token(client_id, force_refresh=True)
            return self._api_request(
                method,
                path_or_url,
                client_id=client_id,
                data=data,
                content_type=content_type,
                expected_status=expected_status,
                retry_auth=False,
            )

        payload = _parse_payload(response.body)
        if response.status not in expected_status:
            message = ""
            if isinstance(payload, dict):
                error = payload.get("error")
                if isinstance(error, dict):
                    message = str(error.get("message") or "")
                elif isinstance(error, str):
                    message = error
                elif payload.get("message"):
                    message = str(payload["message"])
            if response.status == 404:
                message = message or "The backup file was not found."
            elif response.status == 403:
                message = message or "Google Drive denied access. Connect Google Drive again."
            elif response.status == 401:
                message = "Google Drive rejected the sign-in. Connect Google Drive again."
            else:
                message = message or f"Google Drive returned HTTP {response.status}."
            raise GitHubApiError(message, status=response.status, payload=payload)
        return response.status, payload

    def get_user(self, client_id: str) -> dict[str, Any]:
        _, payload = self._api_request("GET", "/about?fields=user", client_id=client_id)
        user = payload.get("user") if isinstance(payload, dict) else None
        if not isinstance(user, dict):
            raise GitHubError("Google Drive returned an unexpected user response.")
        login = user.get("emailAddress") or user.get("displayName") or ""
        if not login:
            raise GitHubError("Google Drive returned an empty user name.")
        return {"login": str(login)}

    # ------------------------------------------------------------------ backup files
    @staticmethod
    def _escape_query(value: str) -> str:
        return value.replace("\\", "\\\\").replace("'", "\\'")

    def _list_files(self, client_id: str, query_parts: list[str], *, fields: str = "files(id,name,mimeType)") -> list[dict[str, Any]]:
        query = urllib.parse.urlencode(
            {
                "q": " and ".join(query_parts),
                "spaces": "appDataFolder",
                "fields": fields,
                "pageSize": "1000",
            }
        )
        _, payload = self._api_request(
            "GET", f"/files?{query}", client_id=client_id, expected_status=(200, 404)
        )
        if not isinstance(payload, dict):
            return []
        files = payload.get("files")
        if not isinstance(files, list):
            return []
        return [item for item in files if isinstance(item, dict) and isinstance(item.get("id"), str)]

    def _find_folder(self, client_id: str, name: str, parent_id: str) -> str | None:
        escaped = self._escape_query(name)
        entries = self._list_files(
            client_id,
            [
                f"name = '{escaped}'",
                "mimeType = 'application/vnd.google-apps.folder'",
                f"'{self._escape_query(parent_id)}' in parents",
                "trashed = false",
            ],
            fields="files(id,name,mimeType)",
        )
        for entry in entries:
            if (
                entry.get("name") == name
                and entry.get("mimeType", "application/vnd.google-apps.folder")
                == "application/vnd.google-apps.folder"
            ):
                file_id = entry.get("id")
                if isinstance(file_id, str) and file_id:
                    return file_id
        return None

    def _ensure_folder(self, client_id: str, name: str, parent_id: str) -> str:
        existing = self._find_folder(client_id, name, parent_id)
        if existing:
            return existing
        metadata = json.dumps(
            {
                "name": name,
                "mimeType": "application/vnd.google-apps.folder",
                "parents": [parent_id],
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        _, payload = self._api_request(
            "POST",
            "/files",
            client_id=client_id,
            data=metadata,
            content_type="application/json",
            expected_status=(200, 201),
        )
        if isinstance(payload, dict) and isinstance(payload.get("id"), str) and payload["id"]:
            return payload["id"]
        raise GitHubError(f"Google Drive did not return an id for folder {name}.")

    def _find_backup_folder(self, client_id: str) -> str | None:
        parent = "appDataFolder"
        for part in BACKUP_PATH_PREFIX.split("/"):
            if not part:
                continue
            found = self._find_folder(client_id, part, parent)
            if not found:
                return None
            parent = found
        return parent

    def _ensure_backup_folder(self, client_id: str) -> str:
        parent = "appDataFolder"
        for part in BACKUP_PATH_PREFIX.split("/"):
            if not part:
                continue
            parent = self._ensure_folder(client_id, part, parent)
        return parent

    def _list_backup_files(self, client_id: str, folder_id: str | None = None) -> list[dict[str, Any]]:
        if not folder_id:
            folder_id = self._ensure_backup_folder(client_id)
        entries = self._list_files(
            client_id,
            [f"'{self._escape_query(folder_id)}' in parents", "trashed = false"],
            fields="files(id,name,mimeType)",
        )
        return [
            item
            for item in entries
            if isinstance(item.get("name"), str)
            and item["name"].endswith(".json")
            and item.get("mimeType") != "application/vnd.google-apps.folder"
        ]

    def _list_legacy_files(self, client_id: str) -> list[dict[str, Any]]:
        # Older versions stored flat <device_id>.json files directly in
        # appDataFolder. New monthly files live inside the nested backup folder.
        entries = self._list_files(
            client_id,
            ["'appDataFolder' in parents", "trashed = false"],
            fields="files(id,name,mimeType)",
        )
        return [
            item
            for item in entries
            if isinstance(item.get("name"), str)
            and legacy_device_id(item["name"]) is not None
            and item.get("mimeType") != "application/vnd.google-apps.folder"
        ]

    def _get_file_text(self, client_id: str, file_id: str, *, retry_auth: bool = True) -> str | None:
        token = self.ensure_access_token(client_id)
        url = f"{GOOGLE_DRIVE_API_BASE}/files/{urllib.parse.quote(file_id, safe='')}?alt=media"
        headers = {
            "Authorization": f"Bearer {token}",
            "User-Agent": _USER_AGENT,
        }
        try:
            response: HttpResponse = self.transport.request(
                "GET", url, headers=headers, data=None, timeout=25.0
            )
        except (OSError, TimeoutError) as exc:
            raise GitHubError("Cannot reach Google Drive. Check your internet connection.") from exc
        except Exception as exc:
            raise GitHubError(f"Cannot reach Google Drive: {exc}") from exc
        if response.status == 401 and retry_auth and self.tokens:
            self.ensure_access_token(client_id, force_refresh=True)
            return self._get_file_text(client_id, file_id, retry_auth=False)
        if response.status != 200:
            raise GitHubApiError(
                f"Cannot download backup file (HTTP {response.status}).",
                status=response.status,
            )
        return response.body.decode("utf-8", errors="replace")

    def _update_file_media(self, client_id: str, file_id: str, doc: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        _, payload = self._api_request(
            "PATCH",
            f"{GOOGLE_DRIVE_UPLOAD_BASE}/files/{urllib.parse.quote(file_id, safe='')}?uploadType=media",
            client_id=client_id,
            data=body,
            content_type="application/json",
        )
        return payload if isinstance(payload, dict) else {}

    def _create_file(self, client_id: str, name: str, doc: dict[str, Any], parent_id: str) -> dict[str, Any]:
        body = json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        boundary = f"gnome-time-tracker-{secrets.token_hex(8)}"
        metadata = json.dumps(
            {"name": name, "parents": [parent_id]},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        multipart = (
            f"--{boundary}\r\n".encode("ascii")
            + b"Content-Type: application/json; charset=UTF-8\r\n\r\n"
            + metadata
            + f"\r\n--{boundary}\r\n".encode("ascii")
            + b"Content-Type: application/json\r\n\r\n"
            + body
            + f"\r\n--{boundary}--\r\n".encode("ascii")
        )
        _, payload = self._api_request(
            "POST",
            f"{GOOGLE_DRIVE_UPLOAD_BASE}/files?uploadType=multipart",
            client_id=client_id,
            data=multipart,
            content_type=f"multipart/related; boundary={boundary}",
            expected_status=(200, 201),
        )
        return payload if isinstance(payload, dict) else {}

    def pull_remote_docs(
        self,
        client_id: str,
        repo: dict[str, Any],
        skip_device_id: str = "",
        *,
        months: list[str] | None = None,
        migrate_legacy: bool = True,
    ) -> list[dict[str, Any]]:
        """Download monthly backup documents, migrating legacy flat files.

        ``months`` optionally limits returned documents to those UTC+0 months.
        Legacy flat ``<device_id>.json`` files are always converted and copied
        into the new folder/monthly format when missing, without deleting the
        old files. Own-device documents are skipped when ``skip_device_id`` is
        set; pass an empty string to aggregate all devices.
        """
        month_filter = {m for m in (months or []) if valid_month_key(m)} if months is not None else None
        folder_id = self._find_backup_folder(client_id)
        files = self._list_backup_files(client_id, folder_id) if folder_id else []
        existing_names = {str(entry.get("name") or "") for entry in files}
        docs: list[dict[str, Any]] = []
        for entry in files:
            filename = str(entry.get("name") or "")
            parsed = parse_monthly_filename(filename)
            if not parsed:
                continue
            dev_id, month = parsed
            if dev_id and skip_device_id and dev_id == skip_device_id:
                continue
            if month_filter is not None and month not in month_filter:
                continue
            text = self._get_file_text(client_id, str(entry["id"]))
            if text is None:
                continue
            try:
                doc = json.loads(text)
            except ValueError as exc:
                raise GitHubError(f"Backup file {filename} is not valid JSON.") from exc
            if isinstance(doc, dict):
                if not doc.get("month"):
                    doc["month"] = month
                docs.append(doc)

        if migrate_legacy:
            for entry in self._list_legacy_files(client_id):
                filename = str(entry.get("name") or "")
                legacy_dev = legacy_device_id(filename)
                if not legacy_dev:
                    continue
                text = self._get_file_text(client_id, str(entry["id"]))
                if text is None:
                    continue
                try:
                    legacy_doc = json.loads(text)
                except ValueError as exc:
                    raise GitHubError(f"Backup file {filename} is not valid JSON.") from exc
                if not isinstance(legacy_doc, dict):
                    continue
                converted = split_legacy_doc(
                    legacy_doc,
                    device_id=legacy_dev,
                    fallback_now=self.clock(),
                )
                for month, month_doc in converted.items():
                    doc_device = str(month_doc.get("device_id") or legacy_dev)
                    target_name = monthly_filename(doc_device, month)
                    created = False
                    if target_name not in existing_names:
                        if not folder_id:
                            folder_id = self._ensure_backup_folder(client_id)
                        self._create_file(client_id, target_name, month_doc, folder_id)
                        existing_names.add(target_name)
                        created = True
                    if not created:
                        continue
                    if skip_device_id and doc_device == skip_device_id:
                        continue
                    if month_filter is not None and month not in month_filter:
                        continue
                    docs.append(month_doc)

        return docs

    def push_backup(
        self,
        client_id: str,
        repo: dict[str, Any],
        device_id: str,
        doc: dict[str, Any],
    ) -> dict[str, Any]:
        month = valid_month_key(doc.get("month")) if isinstance(doc, dict) else None
        if not month:
            month = month_key(
                doc.get("generated_at") if isinstance(doc, dict) else time.time()
            )
        name = monthly_filename(device_id, month)
        folder_id = self._ensure_backup_folder(client_id)
        existing_id = ""
        for entry in self._list_backup_files(client_id, folder_id):
            if entry.get("name") == name:
                existing_id = str(entry["id"])
                break
        if existing_id:
            return self._update_file_media(client_id, existing_id, doc)
        return self._create_file(client_id, name, doc, folder_id)
