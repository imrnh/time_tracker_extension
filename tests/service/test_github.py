from __future__ import annotations

import base64
import json
import unittest

from fakes import FakeTransport, form_data

from gnome_time_tracker.github import (
    AuthError,
    DeviceFlowError,
    GitHubClient,
    GitHubError,
    _tokens_from_payload,
)
from gnome_time_tracker.tokens import MemoryTokenStore


class Clock:
    def __init__(self, value: float):
        self.value = value

    def __call__(self) -> float:
        return self.value


class GitHubClientTestBase(unittest.TestCase):
    def setUp(self):
        self.clock = Clock(1_800_000_000.0)
        self.transport = FakeTransport()
        self.tokens = MemoryTokenStore()
        self.client = GitHubClient(self.tokens, self.transport, clock=self.clock)

    def give_tokens(self, *, access="access-1", refresh="refresh-1", access_expires_in=3600, refresh_expires_in=86400):
        now = self.clock()
        data = {
            "access_token": access,
            "refresh_token": refresh,
            "access_expires_at": now + access_expires_in if access_expires_in is not None else 0.0,
            "refresh_expires_at": now + refresh_expires_in if refresh_expires_in is not None else 0.0,
        }
        self.tokens.save(data)
        self.client.load_tokens()
        return data


class DeviceFlowTests(GitHubClientTestBase):
    def test_device_flow_pending_then_success_and_refresh(self):
        state = {"polls": 0, "refreshes": 0}
        self.transport.add(
            "POST",
            "/login/device/code",
            (200, {
                "device_code": "dev-code",
                "user_code": "WDJB-MJHT",
                "verification_uri": "https://github.com/login/device",
                "expires_in": 900,
                "interval": 5,
            }),
        )

        def token_handler(_method, _url, _headers, data):
            form = form_data(data)
            if form.get("grant_type") == "refresh_token":
                state["refreshes"] += 1
                assert form["refresh_token"] == "refresh-2"
                assert form["client_id"] == "cid-123"
                assert "client_secret" not in form
                return 200, {
                    "access_token": "access-refreshed",
                    "refresh_token": "refresh-3",
                    "expires_in": 28800,
                    "refresh_token_expires_in": 15897600,
                    "token_type": "bearer",
                    "scope": "",
                }
            state["polls"] += 1
            assert form["client_id"] == "cid-123"
            assert form["device_code"] == "dev-code"
            assert form["grant_type"] == "urn:ietf:params:oauth:grant-type:device_code"
            assert "client_secret" not in form
            if state["polls"] == 1:
                return 200, {"error": "authorization_pending", "error_description": "pending"}
            if state["polls"] == 2:
                return 200, {"error": "slow_down", "error_description": "slow down"}
            return 200, {
                "access_token": "access-token",
                "refresh_token": "refresh-2",
                "expires_in": 28800,
                "refresh_token_expires_in": 15897600,
                "token_type": "bearer",
                "scope": "",
            }

        self.transport.add("POST", "/login/oauth/access_token", token_handler)

        flow = self.client.start_device_flow("cid-123")
        self.assertEqual(flow["user_code"], "WDJB-MJHT")
        self.assertEqual(flow["interval"], 5)
        self.assertEqual(flow["expires_in"], 900)

        with self.assertRaises(DeviceFlowError) as first:
            self.client.poll_device_flow("cid-123", "dev-code")
        self.assertEqual(first.exception.code, "authorization_pending")
        with self.assertRaises(DeviceFlowError) as second:
            self.client.poll_device_flow("cid-123", "dev-code")
        self.assertEqual(second.exception.code, "slow_down")
        self.assertIsNone(self.client.tokens)

        tokens = self.client.poll_device_flow("cid-123", "dev-code")
        self.assertEqual(tokens["access_token"], "access-token")
        self.assertEqual(tokens["refresh_token"], "refresh-2")
        self.assertEqual(tokens["expires_at"], self.clock() + 28800)
        self.assertEqual(tokens["access_expires_at"], self.clock() + 28800)
        self.assertEqual(tokens["refresh_expires_at"], self.clock() + 15897600)
        self.assertEqual(self.tokens.load()["access_token"], "access-token")

        # Expire the access token and confirm transparent refresh.
        self.clock.value += 28801
        self.assertTrue(self.client.credentials_usable(), "refresh token is still usable")
        new_token = self.client.ensure_access_token("cid-123")
        self.assertEqual(new_token, "access-refreshed")
        self.assertEqual(state["refreshes"], 1)
        stored = self.tokens.load()
        self.assertEqual(stored["access_token"], "access-refreshed")
        self.assertEqual(stored["refresh_token"], "refresh-3")

    def test_contract_expiry_field_is_accepted(self):
        self.tokens.save({
            "access_token": "contract-access",
            "refresh_token": "contract-refresh",
            "expires_at": self.clock() + 3600,
            "refresh_expires_at": self.clock() + 86400,
        })
        self.client.load_tokens()
        self.assertTrue(self.client.credentials_usable())
        self.assertEqual(self.client.ensure_access_token("cid-123"), "contract-access")

    def test_rotated_refresh_token_does_not_inherit_old_expiry(self):
        now = self.clock()
        tokens = _tokens_from_payload(
            {"access_token": "new-access", "refresh_token": "new-refresh"},
            now,
            previous_refresh="old-refresh",
            previous_refresh_expires=now + 100,
        )
        self.assertEqual(tokens["refresh_expires_at"], 0.0)

    def test_device_flow_error_responses(self):
        self.transport.add("POST", "/login/device/code", (200, {"error": "device_flow_disabled", "error_description": "disabled"}))
        with self.assertRaisesRegex(GitHubError, "Device flow is not enabled"):
            self.client.start_device_flow("cid")

        self.transport.add("POST", "/login/oauth/access_token", (200, {"error": "access_denied", "error_description": "denied"}))
        with self.assertRaisesRegex(DeviceFlowError, "cancelled") as ctx:
            self.client.poll_device_flow("cid", "dev")
        self.assertEqual(ctx.exception.code, "access_denied")

        self.transport = FakeTransport()
        self.client.transport = self.transport
        self.transport.add("POST", "/login/oauth/access_token", (200, {"error": "expired_token"}))
        with self.assertRaisesRegex(DeviceFlowError, "expired") as ctx:
            self.client.poll_device_flow("cid", "dev")
        self.assertEqual(ctx.exception.code, "expired_token")

    def test_refresh_requires_valid_refresh_token(self):
        self.give_tokens(access="a", refresh="", access_expires_in=-10, refresh_expires_in=0)
        with self.assertRaisesRegex(AuthError, "expired"):
            self.client.ensure_access_token("cid")
        self.give_tokens(access="a", refresh="r", access_expires_in=-10, refresh_expires_in=-1)
        with self.assertRaisesRegex(AuthError, "expired"):
            self.client.ensure_access_token("cid")

    def test_network_errors_are_friendly(self):
        def boom(*_args):
            raise TimeoutError("timed out")

        self.transport.add("POST", "/login/device/code", boom)
        with self.assertRaisesRegex(GitHubError, "Cannot reach GitHub"):
            self.client.start_device_flow("cid")


class ApiAndRepoTransportTests(GitHubClientTestBase):
    def test_401_triggers_one_refresh_and_retry(self):
        self.give_tokens(access="old-access", refresh="r1", access_expires_in=1000, refresh_expires_in=86400)
        refresh_calls = []
        user_calls = []

        def token_handler(_method, _url, _headers, data):
            form = form_data(data)
            refresh_calls.append(form)
            return 200, {
                "access_token": "new-access",
                "refresh_token": "r2",
                "expires_in": 28800,
                "refresh_token_expires_in": 15897600,
            }

        def user_handler(_method, _url, headers, _data):
            user_calls.append(headers.get("Authorization"))
            if headers.get("Authorization") == "Bearer old-access":
                return 401, {"message": "Bad credentials"}
            return 200, {"login": "octocat", "id": 1}

        self.transport.add("POST", "/login/oauth/access_token", token_handler)
        self.transport.add("GET", "/user", user_handler)

        user = self.client.get_user("cid-abc")
        self.assertEqual(user["login"], "octocat")
        self.assertEqual(user_calls, ["Bearer old-access", "Bearer new-access"])
        self.assertEqual(len(refresh_calls), 1)
        self.assertEqual(refresh_calls[0]["grant_type"], "refresh_token")
        self.assertNotIn("client_secret", refresh_calls[0])
        self.assertEqual(self.tokens.load()["access_token"], "new-access")
        self.assertEqual(self.tokens.load()["refresh_token"], "r2")

    def test_create_repo_and_422_existing_repo_fallback(self):
        self.give_tokens()
        repo_payload = {
            "name": "time-tracker-data",
            "full_name": "octocat/time-tracker-data",
            "owner": {"login": "octocat"},
            "private": True,
            "default_branch": "main",
        }

        # 1) New repository.
        self.transport.add("POST", "/user/repos", (201, repo_payload))
        repo = self.client.create_or_connect_repo("cid", "octocat", "time-tracker-data")
        self.assertEqual(repo["full_name"], "octocat/time-tracker-data")
        self.assertEqual(repo["branch"], "main")
        post_call = [c for c in self.transport.calls if c["method"] == "POST" and c["url"].endswith("/user/repos")][0]
        sent = json.loads(post_call["data"])
        self.assertEqual(
            sent,
            {
                "name": "time-tracker-data",
                "private": True,
                "auto_init": True,
                "description": "Time Tracker backup data",
            },
        )

        # 2) 422 -> existing accessible repo.
        self.transport = FakeTransport()
        self.client.transport = self.transport
        self.transport.add("POST", "/user/repos", (422, {"message": "name already exists"}))
        self.transport.add("GET", "/repos/octocat/existing-data", (200, dict(repo_payload, name="existing-data", full_name="octocat/existing-data")))
        repo = self.client.create_or_connect_repo("cid", "octocat", "existing-data")
        self.assertEqual(repo["full_name"], "octocat/existing-data")
        self.assertTrue(any(c["method"] == "GET" and "/repos/octocat/existing-data" in c["url"] for c in self.transport.calls))

        # 3) 422 -> existing but inaccessible -> helpful error.
        self.transport = FakeTransport()
        self.client.transport = self.transport
        self.transport.add("POST", "/user/repos", (422, {"message": "name already exists"}))
        self.transport.add("GET", "/repos/octocat/hidden-data", (404, {"message": "Not Found"}))
        with self.assertRaisesRegex(GitHubError, "cannot access"):
            self.client.create_or_connect_repo("cid", "octocat", "hidden-data")

    def test_create_repo_rejects_public_existing_repo(self):
        self.give_tokens()
        self.transport.add("POST", "/user/repos", (422, {"message": "exists"}))
        self.transport.add(
            "GET",
            "/repos/octocat/public-data",
            (200, {
                "name": "public-data",
                "full_name": "octocat/public-data",
                "owner": {"login": "octocat"},
                "private": False,
                "default_branch": "main",
            }),
        )
        with self.assertRaisesRegex(GitHubError, "must be private"):
            self.client.create_or_connect_repo("cid", "octocat", "public-data")

    def test_error_messages_for_api_failures(self):
        self.give_tokens()
        self.transport.add("POST", "/user/repos", (403, {"message": "Resource not accessible by integration"}))
        with self.assertRaisesRegex(GitHubError, "Resource not accessible"):
            self.client.create_or_connect_repo("cid", "octocat", "data")
        self.transport.add("GET", "/user", lambda *_: (_ for _ in ()).throw(TimeoutError("offline")))
        with self.assertRaisesRegex(GitHubError, "Cannot reach GitHub"):
            self.client.get_user("cid")


class BackupTransportTests(GitHubClientTestBase):
    NEW_DIR = "/contents/shell_time_tracker/usage_data/device"

    def repo(self):
        return {"owner": "octocat", "name": "data", "full_name": "octocat/data", "branch": "main"}

    def test_push_monthly_file_first_time_and_update_with_sha(self):
        self.give_tokens()
        state = {"sha": None, "puts": [], "urls": []}

        def get_contents(_method, url, _headers, _data):
            state["urls"].append(url)
            if state["sha"]:
                return 200, {"sha": state["sha"], "content": ""}
            return 404, {"message": "Not Found"}

        def put_contents(_method, url, _headers, data):
            state["urls"].append(url)
            body = json.loads(data)
            state["puts"].append(body)
            return 201, {"content": {"sha": "new-sha"}, "commit": {"sha": "commit-1"}}

        path = f"{self.NEW_DIR}/dev-1_2026-12.json"
        self.transport.add("GET", path, get_contents)
        self.transport.add("PUT", path, put_contents)
        doc = {
            "schema": 1,
            "device_id": "dev-1",
            "month": "2026-12",
            "projects": [],
            "task_types": [],
            "entries": [],
        }

        self.client.push_backup("cid", self.repo(), "dev-1", doc)
        self.assertNotIn("sha", state["puts"][0])
        self.assertEqual(state["puts"][0]["branch"], "main")
        decoded = json.loads(base64.b64decode(state["puts"][0]["content"]).decode("utf-8"))
        self.assertEqual(decoded, doc)
        self.assertIn("Backup:", state["puts"][0]["message"])
        self.assertTrue(all("shell_time_tracker/usage_data/device/dev-1_2026-12.json" in u for u in state["urls"]))

        state["sha"] = "old-sha"
        self.client.push_backup("cid", self.repo(), "dev-1", doc)
        self.assertEqual(state["puts"][1]["sha"], "old-sha")

    def test_push_without_month_uses_generated_at_utc_month(self):
        self.give_tokens()
        paths = []

        def put_contents(_method, url, _headers, _data):
            paths.append(url)
            return 201, {"commit": {"sha": "ok"}}

        self.transport.add("GET", self.NEW_DIR, (404, {"message": "Not Found"}))
        self.transport.add("PUT", self.NEW_DIR, put_contents)
        doc = {
            "schema": 1,
            "device_id": "dev-1",
            "generated_at": 1_767_225_600.0,  # 2026-01-01 00:00 UTC
            "projects": [],
            "task_types": [],
            "entries": [],
        }
        self.client.push_backup("cid", self.repo(), "dev-1", doc)
        self.assertEqual(len(paths), 1)
        self.assertIn("dev-1_2026-01.json", paths[0])

    def test_push_retries_conflict_with_new_sha(self):
        self.give_tokens()
        state = {"gets": 0, "puts": 0, "shas_used": []}

        def get_contents(_method, _url, _headers, _data):
            state["gets"] += 1
            return 200, {"sha": "sha-a" if state["gets"] == 1 else "sha-b", "content": ""}

        def put_contents(_method, _url, _headers, data):
            state["puts"] += 1
            body = json.loads(data)
            state["shas_used"].append(body.get("sha"))
            if state["puts"] == 1:
                return 409, {"message": "sha does not match"}
            return 200, {"commit": {"sha": "ok"}}

        path = f"{self.NEW_DIR}/dev-1_2026-12.json"
        self.transport.add("GET", path, get_contents)
        self.transport.add("PUT", path, put_contents)
        self.client.push_backup("cid", self.repo(), "dev-1", {"schema": 1, "month": "2026-12"})
        self.assertEqual(state["shas_used"], ["sha-a", "sha-b"])
        self.assertEqual(state["puts"], 2)

    def test_pull_monthly_docs_skips_own_device_and_filters_months(self):
        self.give_tokens()
        docs = {
            "dev-1_2026-12.json": {"schema": 1, "device_id": "dev-1", "month": "2026-12", "entries": []},
            "dev-2_2026-12.json": {"schema": 1, "device_id": "dev-2", "month": "2026-12", "entries": [{"id": "dec"}]},
            "dev-2_2026-11.json": {"schema": 1, "device_id": "dev-2", "month": "2026-11", "entries": [{"id": "nov"}]},
        }
        listing = [
            {"name": name, "path": f"shell_time_tracker/usage_data/device/{name}", "type": "file"}
            for name in docs
        ] + [
            {"name": "notes.txt", "path": "shell_time_tracker/usage_data/device/notes.txt", "type": "file"},
        ]

        self.transport.add("GET", f"{self.NEW_DIR}?ref=main", (200, listing))
        for name, doc in docs.items():
            content = base64.b64encode(json.dumps(doc).encode()).decode()
            self.transport.add("GET", f"{self.NEW_DIR}/{name}", (200, {"content": content}))
        self.transport.add("GET", "/contents/data/devices", (404, {"message": "Not Found"}))

        got = self.client.pull_remote_docs("cid", self.repo(), "dev-1")
        self.assertEqual(sorted(d["entries"][0]["id"] for d in got), ["dec", "nov"])
        self.assertTrue(all(d["device_id"] == "dev-2" for d in got))
        self.assertFalse(any("dev-1_2026-12.json" in c["url"] for c in self.transport.calls))
        self.assertFalse(any("notes.txt" in c["url"] for c in self.transport.calls))

        only_dec = self.client.pull_remote_docs("cid", self.repo(), "dev-1", months=["2026-12"])
        self.assertEqual([d["entries"][0]["id"] for d in only_dec], ["dec"])

    def test_pull_migrates_legacy_data_devices_backups(self):
        self.give_tokens()
        legacy = {
            "schema": 1,
            "device_id": "dev-2",
            "generated_at": 1_766_000_000.0,
            "projects": [{"id": "p1", "name": "P", "created_at": 1.0, "updated_at": 1.0, "deleted": False}],
            "task_types": [{"id": "t1", "project_id": "p1", "name": "T", "created_at": 1.0, "updated_at": 1.0, "deleted": False}],
            "entries": [
                {"id": "nov", "project_id": "p1", "task_type_id": "t1", "task_name": "Nov",
                 "start_ts": 1_764_000_000.0, "end_ts": 1_764_000_600.0, "updated_at": 1.0, "deleted": False},
                {"id": "dec", "project_id": "p1", "task_type_id": "t1", "task_name": "Dec",
                 "start_ts": 1_766_800_000.0, "end_ts": 1_766_800_600.0, "updated_at": 1.0, "deleted": False},
            ],
        }
        # 1_764_000_000 = 2025-11-24, 1_766_800_000 = 2025-12-26 UTC
        content = base64.b64encode(json.dumps(legacy).encode()).decode()
        puts = {}

        def put_handler(_method, url, _headers, data):
            name = url.split("/")[-1].split("?")[0]
            body = json.loads(data)
            puts[name] = json.loads(base64.b64decode(body["content"]).decode())
            return 201, {"commit": {"sha": name}}

        self.transport.add("GET", f"{self.NEW_DIR}?ref=main", (404, {"message": "Not Found"}))
        self.transport.add("GET", "/contents/data/devices?ref=main", (200, [
            {"name": "dev-2.json", "path": "data/devices/dev-2.json", "type": "file"},
        ]))
        self.transport.add("GET", "/contents/data/devices/dev-2.json", (200, {"content": content}))
        self.transport.add("PUT", self.NEW_DIR, put_handler)

        got = self.client.pull_remote_docs("cid", self.repo(), "dev-1")
        self.assertEqual(sorted(puts), ["dev-2_2025-11.json", "dev-2_2025-12.json"])
        self.assertEqual([e["id"] for e in puts["dev-2_2025-11.json"]["entries"]], ["nov"])
        self.assertEqual([e["id"] for e in puts["dev-2_2025-12.json"]["entries"]], ["dec"])
        self.assertEqual(puts["dev-2_2025-12.json"]["projects"][0]["name"], "P")
        self.assertEqual(sorted(d["month"] for d in got), ["2025-11", "2025-12"])
        # The legacy file is copied, not deleted or overwritten.
        self.assertFalse(any(c["method"] == "DELETE" for c in self.transport.calls))
        self.assertFalse(any("/contents/data/devices/dev-2.json" in c["url"] and c["method"] != "GET" for c in self.transport.calls))

    def test_missing_backup_directories_return_no_documents(self):
        self.give_tokens()
        self.transport.add("GET", f"{self.NEW_DIR}?ref=main", (404, {"message": "Not Found"}))
        self.transport.add("GET", "/contents/data/devices?ref=main", (404, {"message": "Not Found"}))
        self.assertEqual(self.client.pull_remote_docs("cid", self.repo(), "dev-1"), [])


if __name__ == "__main__":
    unittest.main()
