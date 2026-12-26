"""Tests for the Google Drive OAuth loopback client and token-store providers."""

from __future__ import annotations

import json
import re
import sys
import types
import unittest
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from fakes import FakeTransport, form_data

from gnome_time_tracker.constants import (
    GOOGLE_DRIVE_SCOPE,
    GOOGLE_KEYRING_KIND,
    GOOGLE_OAUTH_TOKEN_URL,
    KEYRING_KIND,
)
from gnome_time_tracker.github import (
    AuthError,
    DeviceFlowError,
    GitHubApiError,
    GitHubError,
)
from gnome_time_tracker.google_drive import GoogleDriveClient
from gnome_time_tracker.tokens import MemoryTokenStore


class Clock:
    def __init__(self, value: float):
        self.value = value

    def __call__(self) -> float:
        return self.value


class GoogleDriveClientTestBase(unittest.TestCase):
    def setUp(self):
        self.clock = Clock(1_800_000_000.0)
        self.transport = FakeTransport()
        self.tokens = MemoryTokenStore()
        self.client = GoogleDriveClient(self.tokens, self.transport, clock=self.clock)

    def tearDown(self):
        self.client.clear_tokens()

    def give_tokens(self, *, access="access-1", refresh="refresh-1", access_expires_in=3600):
        now = self.clock()
        data = {
            "access_token": access,
            "refresh_token": refresh,
            "access_expires_at": now + access_expires_in if access_expires_in is not None else 0.0,
            "refresh_expires_at": 0.0,
            "client_id": "cid-123",
            "client_secret": "secret-123",
        }
        self.tokens.save(data)
        self.client.load_tokens()
        return data

    def add_token_route(self, handler):
        self.transport.add("POST", "oauth2.googleapis.com/token", handler)

    def browser_callback(self, redirect_uri: str, params: dict[str, str]) -> int:
        """Simulate the browser redirecting to the loopback server."""
        url = f"{redirect_uri}?{urllib.parse.urlencode(params)}"
        try:
            with urllib.request.urlopen(url, timeout=5.0) as response:
                return int(response.status)
        except urllib.error.HTTPError as exc:
            return int(exc.code)


class ConfigureTests(GoogleDriveClientTestBase):
    def test_configure_requires_both_values(self):
        with self.assertRaises(GitHubError):
            self.client.configure("", "secret")
        with self.assertRaises(GitHubError):
            self.client.configure("cid", "")

    def test_configure_merges_into_existing_token_record(self):
        self.tokens.save({"access_token": "access-1", "refresh_token": "refresh-1"})
        self.client.configure("cid-123", "secret-123")
        record = self.tokens.load()
        assert record is not None
        assert record["client_id"] == "cid-123"
        assert record["client_secret"] == "secret-123"
        assert record["access_token"] == "access-1"

    def test_start_flow_requires_secret(self):
        with self.assertRaises(AuthError):
            self.client.start_device_flow("cid-123")


class LoopbackFlowTests(GoogleDriveClientTestBase):
    def start_flow(self):
        self.client.configure("cid-123", "secret-123")
        flow = self.client.start_device_flow("cid-123")
        query = urllib.parse.parse_qs(
            urllib.parse.urlparse(flow["verification_uri"]).query
        )
        return flow, {key: values[-1] for key, values in query.items()}

    def test_start_flow_builds_verification_uri(self):
        flow, query = self.start_flow()
        assert flow["user_code"] == ""
        assert flow["device_code"] == query["state"]
        assert flow["expires_in"] > 0
        assert flow["interval"] > 0
        assert query["client_id"] == "cid-123"
        assert query["response_type"] == "code"
        assert query["scope"] == GOOGLE_DRIVE_SCOPE
        assert query["access_type"] == "offline"
        assert query["prompt"] == "consent"
        redirect = query["redirect_uri"]
        parsed = urllib.parse.urlparse(redirect)
        assert parsed.hostname == "127.0.0.1"
        assert parsed.port not in (None, 0)

    def test_poll_pending_then_success_and_token_exchange(self):
        flow, query = self.start_flow()
        with self.assertRaises(DeviceFlowError) as ctx:
            self.client.poll_device_flow("cid-123", flow["device_code"])
        assert ctx.exception.code == "authorization_pending"

        def token_handler(_method, _url, _headers, data):
            form = form_data(data)
            assert form["grant_type"] == "authorization_code"
            assert form["code"] == "auth-code-1"
            assert form["client_id"] == "cid-123"
            assert form["client_secret"] == "secret-123"
            assert form["redirect_uri"] == query["redirect_uri"]
            return 200, {
                "access_token": "access-1",
                "refresh_token": "refresh-1",
                "expires_in": 3600,
                "token_type": "Bearer",
            }

        self.add_token_route(token_handler)
        status = self.browser_callback(
            query["redirect_uri"], {"code": "auth-code-1", "state": query["state"]}
        )
        assert status == 200

        tokens = self.client.poll_device_flow("cid-123", flow["device_code"])
        assert tokens["access_token"] == "access-1"
        assert tokens["refresh_token"] == "refresh-1"
        # Client credentials are kept in the token record.
        record = self.tokens.load()
        assert record is not None
        assert record["client_id"] == "cid-123"
        assert record["client_secret"] == "secret-123"
        # The loopback server was cleaned up.
        assert self.client._flow is None
        assert self.client.credentials_usable()

    def test_poll_access_denied(self):
        flow, query = self.start_flow()
        status = self.browser_callback(
            query["redirect_uri"], {"error": "access_denied", "state": query["state"]}
        )
        assert status == 200
        with self.assertRaises(DeviceFlowError) as ctx:
            self.client.poll_device_flow("cid-123", flow["device_code"])
        assert ctx.exception.code == "access_denied"
        assert self.client._flow is None

    def test_poll_expired(self):
        flow, _query = self.start_flow()
        self.clock.value += flow["expires_in"] + 1
        with self.assertRaises(DeviceFlowError) as ctx:
            self.client.poll_device_flow("cid-123", flow["device_code"])
        assert ctx.exception.code == "expired_token"
        assert self.client._flow is None

    def test_callback_with_wrong_state_is_rejected(self):
        flow, query = self.start_flow()
        status = self.browser_callback(
            query["redirect_uri"], {"code": "auth-code-1", "state": "wrong-state"}
        )
        assert status == 400
        with self.assertRaises(DeviceFlowError) as ctx:
            self.client.poll_device_flow("cid-123", flow["device_code"])
        assert ctx.exception.code == "authorization_pending"

    def test_poll_with_unknown_device_code(self):
        self.start_flow()
        with self.assertRaises(DeviceFlowError) as ctx:
            self.client.poll_device_flow("cid-123", "no-such-state")
        assert ctx.exception.code == "authorization_pending"

    def test_token_exchange_error(self):
        flow, query = self.start_flow()

        def token_handler(_method, _url, _headers, _data):
            return 400, {"error": "invalid_grant", "error_description": "Bad code"}

        self.add_token_route(token_handler)
        self.browser_callback(
            query["redirect_uri"], {"code": "auth-code-1", "state": query["state"]}
        )
        with self.assertRaises(GitHubError):
            self.client.poll_device_flow("cid-123", flow["device_code"])
        assert self.client._flow is None

    def test_clear_tokens_cancels_flow(self):
        flow, _query = self.start_flow()
        assert self.client._flow is not None
        self.client.clear_tokens()
        assert self.client._flow is None
        with self.assertRaises(DeviceFlowError):
            self.client.poll_device_flow("cid-123", flow["device_code"])

    def test_network_failure_during_exchange(self):
        flow, query = self.start_flow()

        def failing_request(method, url, *, headers=None, data=None, timeout=20.0):
            raise OSError("no route")

        self.client.transport = types.SimpleNamespace(request=failing_request)
        self.browser_callback(
            query["redirect_uri"], {"code": "auth-code-1", "state": query["state"]}
        )
        with self.assertRaises(GitHubError) as ctx:
            self.client.poll_device_flow("cid-123", flow["device_code"])
        assert "Cannot reach Google" in str(ctx.exception)


class RefreshTests(GoogleDriveClientTestBase):
    def test_refresh_on_expired_access_token(self):
        self.give_tokens(access_expires_in=-10)
        state = {"refreshes": 0}

        def token_handler(_method, _url, _headers, data):
            form = form_data(data)
            assert form["grant_type"] == "refresh_token"
            assert form["refresh_token"] == "refresh-1"
            assert form["client_id"] == "cid-123"
            assert form["client_secret"] == "secret-123"
            state["refreshes"] += 1
            return 200, {"access_token": "access-2", "expires_in": 3600}

        self.add_token_route(token_handler)
        self.transport.add(
            "GET",
            "/about",
            (200, {"user": {"emailAddress": "user@example.com"}}),
        )
        user = self.client.get_user("cid-123")
        assert user["login"] == "user@example.com"
        assert state["refreshes"] == 1
        record = self.tokens.load()
        assert record is not None
        assert record["access_token"] == "access-2"
        # Google keeps the previous refresh token when none is returned.
        assert record["refresh_token"] == "refresh-1"
        # The refreshed token was used for the API call.
        about_call = [c for c in self.transport.calls if "/about" in c["url"]][-1]
        assert about_call["headers"]["Authorization"] == "Bearer access-2"

    def test_refresh_invalid_grant_becomes_auth_error(self):
        self.give_tokens(access_expires_in=-10)

        def token_handler(_method, _url, _headers, _data):
            return 400, {"error": "invalid_grant", "error_description": "Bad refresh"}

        self.add_token_route(token_handler)
        with self.assertRaises(AuthError):
            self.client.get_user("cid-123")

    def test_credentials_usable_with_refresh_token(self):
        self.give_tokens(access_expires_in=-10)
        assert self.client.credentials_usable()
        self.tokens.clear()
        self.client.load_tokens()
        assert not self.client.credentials_usable()


class FakeDriveBackend:
    """Tiny in-memory Drive appDataFolder/files API fake."""

    def __init__(self, transport):
        self.transport = transport
        self.folders = []  # {id, name, parents}
        self.files = []    # {id, name, parents, content}
        self.creates = []
        self.updates = []
        self.folder_creates = []
        self._next_id = 1
        transport.add("GET", "/files?", self._handle_list)
        transport.add_exact(
            "POST", "https://www.googleapis.com/drive/v3/files",
            self._handle_create_folder
        )
        transport.add("POST", "uploadType=multipart", self._handle_create_file)
        transport.add("PATCH", "/upload/drive/v3/files/", self._handle_update_file)
        transport.add("GET", "/files/", self._handle_get_file)

    def add_folder(self, name, parent):
        folder = {"id": f"folder-{self._next_id}", "name": name, "parents": [parent]}
        self._next_id += 1
        self.folders.append(folder)
        return folder["id"]

    def ensure_backup_folders(self):
        parent = "appDataFolder"
        for name in ("shell_time_tracker", "usage_data", "device"):
            existing = next(
                (f for f in self.folders
                 if f["name"] == name and parent in f["parents"]),
                None
            )
            if existing:
                parent = existing["id"]
            else:
                parent = self.add_folder(name, parent)
        return parent

    def add_file(self, name, parent, content, file_id=None):
        entry = {
            "id": file_id or f"file-{self._next_id}",
            "name": name,
            "parents": [parent],
            "content": content if isinstance(content, bytes) else (
                content.encode() if isinstance(content, str) else json.dumps(content).encode()
            ),
        }
        self._next_id += 1
        self.files.append(entry)
        return entry["id"]

    def _handle_list(self, _method, url, _headers, _data):
        params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        q = params.get("q", [""])[0]
        if "mimeType = 'application/vnd.google-apps.folder'" in q:
            name_match = re.search(r"name = '([^']+)'", q)
            parent_match = re.search(r"'([^']+)' in parents", q)
            name = name_match.group(1) if name_match else ""
            parent = parent_match.group(1) if parent_match else ""
            files = [
                {"id": f["id"], "name": f["name"],
                 "mimeType": "application/vnd.google-apps.folder"}
                for f in self.folders
                if f["name"] == name and parent in f["parents"]
            ]
            return 200, {"files": files}
        parent_match = re.search(r"'([^']+)' in parents", q)
        parent = parent_match.group(1) if parent_match else ""
        files = [
            {"id": f["id"], "name": f["name"], "mimeType": "application/json"}
            for f in self.files
            if parent in f["parents"]
        ]
        return 200, {"files": files}

    def _handle_create_folder(self, _method, _url, _headers, data):
        meta = json.loads(data)
        folder_id = self.add_folder(meta["name"], meta["parents"][0])
        self.folder_creates.append(meta)
        return 200, {"id": folder_id, "name": meta["name"],
                     "mimeType": "application/vnd.google-apps.folder"}

    def _handle_create_file(self, _method, _url, headers, data):
        text = data.decode("utf-8")
        name_match = re.search(r'"name":"([^"]+)"', text)
        parent_match = re.search(r'"parents":\["([^"]+)"\]', text)
        name = name_match.group(1) if name_match else ""
        parent = parent_match.group(1) if parent_match else ""
        # Media body is the JSON after the second blank line in the multipart body.
        parts = text.split("\r\n\r\n")
        media = parts[-1].rsplit("\r\n--", 1)[0] if len(parts) >= 2 else "{}"
        file_id = self.add_file(name, parent, media.encode())
        self.creates.append({"name": name, "parent": parent, "body": media,
                             "headers": headers, "raw": data})
        return 200, {"id": file_id, "name": name}

    def _handle_get_file(self, _method, url, _headers, _data):
        match = re.search(r"/files/([^/?]+)", url)
        file_id = match.group(1) if match else ""
        entry = next((f for f in self.files if f["id"] == file_id), None)
        if not entry:
            return 404, {"error": {"code": 404, "message": "Not Found"}}
        return 200, entry["content"]

    def _handle_update_file(self, _method, url, headers, data):
        match = re.search(r"/files/([^/?]+)", url)
        file_id = match.group(1) if match else ""
        entry = next((f for f in self.files if f["id"] == file_id), None)
        if entry:
            entry["content"] = data
        self.updates.append({"id": file_id, "url": url, "body": data,
                             "headers": headers})
        return 200, {"id": file_id}


class DriveApiTests(GoogleDriveClientTestBase):
    def setUp(self):
        super().setUp()
        self.give_tokens()

    def add_list_route(self, files):
        self.transport.add("GET", "/files?", (200, {"files": files}))

    def test_get_user_display_name_fallback(self):
        self.transport.add(
            "GET", "/about", (200, {"user": {"displayName": "Test User"}})
        )
        user = self.client.get_user("cid-123")
        assert user["login"] == "Test User"

    def test_get_user_empty_raises(self):
        self.transport.add("GET", "/about", (200, {"user": {}}))
        with self.assertRaises(GitHubError):
            self.client.get_user("cid-123")

    def test_pull_remote_docs_skips_own_device_and_filters_months(self):
        backend = FakeDriveBackend(self.transport)
        device_folder = backend.ensure_backup_folders()
        backend.add_file("dev-1_2026-12.json", device_folder,
                         {"device_id": "dev-1", "n": 1})
        backend.add_file("dev-2_2026-12.json", device_folder,
                         {"device_id": "dev-2", "month": "2026-12", "n": 2})
        backend.add_file("dev-2_2026-11.json", device_folder,
                         {"device_id": "dev-2", "month": "2026-11", "n": 3})
        backend.add_file("notes.txt", device_folder, "ignore")
        docs = self.client.pull_remote_docs("cid-123", {}, "dev-1")
        assert sorted((d["month"], d["n"]) for d in docs) == [
            ("2026-11", 3), ("2026-12", 2)
        ]
        assert all(d["device_id"] == "dev-2" for d in docs)
        only_dec = self.client.pull_remote_docs(
            "cid-123", {}, "dev-1", months=["2026-12"]
        )
        assert [d["n"] for d in only_dec] == [2]

    def test_pull_remote_docs_empty_folder(self):
        FakeDriveBackend(self.transport)
        assert self.client.pull_remote_docs("cid-123", {}, "dev-1") == []

    def test_pull_remote_docs_invalid_json(self):
        backend = FakeDriveBackend(self.transport)
        device_folder = backend.ensure_backup_folders()
        backend.add_file("dev-1_2026-12.json", device_folder, b"not json")
        with self.assertRaises(GitHubError):
            self.client.pull_remote_docs("cid-123", {}, "dev-2")

    def test_pull_migrates_legacy_flat_appdata_folder_files(self):
        backend = FakeDriveBackend(self.transport)
        def stamp(y, m, d, h=0):
            return datetime(y, m, d, h, tzinfo=timezone.utc).timestamp()
        legacy = {
            "schema": 1, "device_id": "old-dev", "generated_at": stamp(2026, 12, 20),
            "projects": [{"id": "p1", "name": "Legacy P"}],
            "task_types": [{"id": "t1", "project_id": "p1", "name": "Legacy T"}],
            "entries": [
                {"id": "nov", "project_id": "p1", "task_type_id": "t1",
                 "start_ts": stamp(2026, 11, 15, 9), "end_ts": stamp(2026, 11, 15, 10)},
                {"id": "dec", "project_id": "p1", "task_type_id": "t1",
                 "start_ts": stamp(2026, 12, 15, 9), "end_ts": stamp(2026, 12, 15, 10)},
            ],
        }
        backend.add_file("old-dev.json", "appDataFolder", legacy, file_id="legacy-1")
        docs = self.client.pull_remote_docs("cid-123", {}, "dev-new")
        assert sorted(d["month"] for d in docs) == ["2026-11", "2026-12"]
        assert sorted(c["name"] for c in backend.creates) == [
            "old-dev_2026-11.json", "old-dev_2026-12.json"
        ]
        created = {c["name"]: json.loads(c["body"]) for c in backend.creates}
        assert [e["id"] for e in created["old-dev_2026-11.json"]["entries"]] == ["nov"]
        assert [e["id"] for e in created["old-dev_2026-12.json"]["entries"]] == ["dec"]
        # Old flat file remains in place; nothing is deleted.
        assert any(f["id"] == "legacy-1" for f in backend.files)
        # Own-device legacy data is migrated to the new layout too, but not returned.
        own_backend = FakeDriveBackend(FakeTransport())
        own_legacy = dict(legacy, device_id="dev-1")
        own_backend.add_file("dev-1.json", "appDataFolder", own_legacy, file_id="legacy-own")
        self.client.transport = own_backend.transport
        got = self.client.pull_remote_docs("cid-123", {}, "dev-1")
        assert got == []
        assert sorted(c["name"] for c in own_backend.creates) == [
            "dev-1_2026-11.json", "dev-1_2026-12.json"
        ]

    def test_push_backup_creates_multipart_monthly_file(self):
        backend = FakeDriveBackend(self.transport)
        device_folder = backend.ensure_backup_folders()
        doc = {"schema": 1, "device_id": "dev-9", "month": "2026-12", "entries": [1, 2]}
        result = self.client.push_backup("cid-123", {}, "dev-9", doc)
        assert result["id"]
        assert len(backend.creates) == 1
        created = backend.creates[0]
        assert created["name"] == "dev-9_2026-12.json"
        assert created["parent"] == device_folder
        assert created["headers"]["Content-Type"].startswith("multipart/related; boundary=")
        raw = created["raw"].decode("utf-8")
        assert '"name":"dev-9_2026-12.json"' in raw
        assert f'"parents":["{device_folder}"]' in raw
        assert '"entries":[1,2]' in raw

    def test_push_backup_updates_existing_monthly_file(self):
        backend = FakeDriveBackend(self.transport)
        device_folder = backend.ensure_backup_folders()
        backend.add_file("dev-9_2026-12.json", device_folder, {"old": True},
                         file_id="file-1")
        doc = {"device_id": "dev-9", "month": "2026-12", "entries": []}
        result = self.client.push_backup("cid-123", {}, "dev-9", doc)
        assert result["id"] == "file-1"
        assert len(backend.creates) == 0
        assert len(backend.updates) == 1
        update = backend.updates[0]
        assert "uploadType=media" in update["url"]
        assert json.loads(update["body"].decode("utf-8")) == doc

    def test_api_error_message(self):
        self.transport.add(
            "GET",
            "/files?",
            (403, {"error": {"code": 403, "message": "Insufficient Permission"}}),
        )
        with self.assertRaises(GitHubApiError) as ctx:
            self.client.pull_remote_docs("cid-123", {}, "dev-1")
        assert ctx.exception.status == 403
        assert "Insufficient Permission" in str(ctx.exception)

    def test_network_failure(self):
        def failing_request(method, url, *, headers=None, data=None, timeout=20.0):
            raise OSError("no route")

        self.client.transport = types.SimpleNamespace(request=failing_request)
        with self.assertRaises(GitHubError) as ctx:
            self.client.pull_remote_docs("cid-123", {}, "dev-1")
        assert "Cannot reach Google Drive" in str(ctx.exception)

    def test_401_triggers_refresh_and_retry(self):
        self.give_tokens(access_expires_in=3600)
        state = {"list_calls": 0, "refreshes": 0}

        def token_handler(_method, _url, _headers, _data):
            state["refreshes"] += 1
            return 200, {"access_token": "access-2", "expires_in": 3600}

        self.add_token_route(token_handler)

        def list_handler(_method, _url, headers, _data):
            state["list_calls"] += 1
            if state["list_calls"] == 1:
                return 401, {"error": {"code": 401, "message": "Invalid Credentials"}}
            assert headers.get("Authorization") == "Bearer access-2"
            return 200, {"files": []}

        self.transport.add("GET", "/files?", list_handler)
        assert self.client.pull_remote_docs("cid-123", {}, "dev-1") == []
        assert state["refreshes"] == 1
        assert state["list_calls"] >= 2


class _FakeSecret:
    """Minimal fake of gi.repository.Secret backed by a dict."""

    class SchemaFlags:
        NONE = 0

    class SchemaAttributeType:
        STRING = "string"

    COLLECTION_DEFAULT = "default"
    storage: dict[str, str] = {}

    class Schema:
        @staticmethod
        def new(name, flags, attrs):
            return object()

    @staticmethod
    def password_lookup_sync(schema, attrs, cancellable):
        return _FakeSecret.storage.get(attrs["kind"])

    @staticmethod
    def password_store_sync(schema, attrs, collection, label, secret, cancellable):
        _FakeSecret.storage[attrs["kind"]] = secret
        return True

    @staticmethod
    def password_clear_sync(schema, attrs, cancellable):
        _FakeSecret.storage.pop(attrs["kind"], None)
        return True


class TokenStoreProviderTests(unittest.TestCase):
    def setUp(self):
        _FakeSecret.storage = {}
        self._saved = {name: sys.modules.get(name) for name in ("gi", "gi.repository")}
        gi = types.ModuleType("gi")
        gi.require_version = lambda *args, **kwargs: None
        repository = types.ModuleType("gi.repository")
        repository.Secret = _FakeSecret
        gi.repository = repository
        sys.modules["gi"] = gi
        sys.modules["gi.repository"] = repository

    def tearDown(self):
        for name, module in self._saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module

    def test_provider_kinds_are_separated(self):
        from gnome_time_tracker.tokens import SecretTokenStore, default_token_store

        github_store = SecretTokenStore(kind=KEYRING_KIND, label="GitHub")
        google_store = SecretTokenStore(kind=GOOGLE_KEYRING_KIND, label="Google Drive")
        github_store.save({"access_token": "gh-token"})
        google_store.save({"access_token": "gdrive-token"})
        assert github_store.load() == {"access_token": "gh-token"}
        assert google_store.load() == {"access_token": "gdrive-token"}

        google_store.clear()
        assert google_store.load() is None
        assert github_store.load() == {"access_token": "gh-token"}

        store = default_token_store(kind=GOOGLE_KEYRING_KIND, label="Google Drive")
        assert isinstance(store, SecretTokenStore)
        assert store._kind == GOOGLE_KEYRING_KIND

    def test_memory_store_remains_compatible(self):
        store = MemoryTokenStore({"access_token": "a"})
        assert store.load() == {"access_token": "a"}
        store.save({"access_token": "b"})
        assert store.load() == {"access_token": "b"}
        store.clear()
        assert store.load() is None


if __name__ == "__main__":
    unittest.main()
