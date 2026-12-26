from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from fakes import FakeGoogleCloudClient
from gnome_time_tracker.github import GitHubClient
from gnome_time_tracker.service import TimeTrackerService
from gnome_time_tracker.tokens import MemoryTokenStore

UTC = ZoneInfo("UTC")


def stamp(year, month, day, hour=0, minute=0, second=0):
    return datetime(year, month, day, hour, minute, second, tzinfo=UTC).timestamp()


class ServiceDispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = [stamp(2026, 12, 20, 12, 0)]
        self.tokens = MemoryTokenStore()
        self.google_client = FakeGoogleCloudClient(MemoryTokenStore())
        self.service = TimeTrackerService(
            self.tmp.name,
            tz=UTC,
            clock=lambda: self.now[0],
            token_store=self.tokens,
            google_client=self.google_client,
            enable_extension=False,
            start_worker=False,
            default_client_id="default-cid",
        )
        self.addCleanup(self.service.cloud.stop)

    def call(self, method, *args):
        return json.loads(self.service.dispatch(method, list(args)))

    def test_initial_snapshot(self):
        snap = self.call("GetSnapshot")
        self.assertEqual(snap["version"], 1)
        self.assertEqual(snap["now"], self.now[0])
        self.assertIsNone(snap["active"])
        self.assertEqual(snap["projects"], [])
        self.assertEqual(snap["sync"], {"state": "not_connected", "label": "Not connected", "detail": ""})
        self.assertFalse(snap["github"]["connected"])
        self.assertEqual(snap["github"]["login_status"], "idle")
        self.assertEqual(snap["github"]["default_client_id"], "default-cid")
        self.assertEqual(snap["github"]["client_id"], "")
        self.assertEqual(snap["settings"], {
            "cloud_provider": "github",
            "week_start": "saturday",
        })
        self.assertEqual(snap["cloud_provider"], "github")
        self.assertEqual(snap["cloud"]["provider"], "github")
        self.assertFalse(snap["google_drive"]["connected"])

    def test_full_mutation_flow_through_dispatch(self):
        result = self.call("AddProject", "  Thesis  ")
        self.assertTrue(result["ok"])
        project = result["snapshot"]["projects"][0]
        self.assertEqual(project["name"], "Thesis")

        result = self.call("AddProject", "thesis")
        self.assertFalse(result["ok"])
        self.assertIn("already exists", result["error"])

        result = self.call("AddTaskType", project["id"], "Writing")
        self.assertTrue(result["ok"])
        task_type = result["snapshot"]["projects"][0]["task_types"][0]
        self.assertEqual(task_type["name"], "Writing")

        result = self.call("RenameProject", project["id"], "Research")
        self.assertTrue(result["ok"])
        self.assertEqual(result["snapshot"]["projects"][0]["name"], "Research")
        result = self.call("RenameTaskType", task_type["id"], "Drafting")
        self.assertTrue(result["ok"])
        self.assertEqual(result["snapshot"]["projects"][0]["task_types"][0]["name"], "Drafting")

        result = self.call("StartTimer", "Chapter 1", project["id"], task_type["id"], 0.0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["snapshot"]["active"]["task_name"], "Chapter 1")
        self.assertEqual(result["snapshot"]["active"]["start_ts"], self.now[0])
        self.now[0] += 90
        result = self.call("StopTimer")
        self.assertTrue(result["ok"])
        self.assertIsNone(result["snapshot"]["active"])

        entries = self.call("GetEntries", project["id"])
        self.assertTrue(entries["ok"])
        self.assertEqual(len(entries["entries"]), 1)
        row = entries["entries"][0]
        self.assertEqual(row["duration"], 90)
        self.assertEqual(row["project_name"], "Research")
        self.assertEqual(row["task_type_name"], "Drafting")

        manual = self.call(
            "AddManualEntry", "Extra", project["id"], task_type["id"],
            self.now[0] - 1800, self.now[0] - 600,
        )
        self.assertTrue(manual["ok"])
        entries = self.call("GetEntries", project["id"])["entries"]
        self.assertEqual(len(entries), 2)
        manual_row = next(e for e in entries if e["task_name"] == "Extra")
        self.assertEqual(entries[0]["task_name"], "Chapter 1")  # newest end time first
        manual_id = manual_row["id"]

        updated = self.call(
            "UpdateEntry", manual_id, "Extra edited", project["id"], task_type["id"],
            self.now[0] - 1800, self.now[0] - 300,
        )
        self.assertTrue(updated["ok"])
        entries = self.call("GetEntries", project["id"])["entries"]
        edited = next(e for e in entries if e["id"] == manual_id)
        self.assertEqual(edited["task_name"], "Extra edited")
        self.assertEqual(edited["duration"], 1500)

        report = self.call("GetDashboard", "day", 0)
        self.assertTrue(report["ok"])
        self.assertEqual(report["report"]["total_seconds"], 90 + 1500)
        self.assertEqual(report["report"]["by_project"][0]["name"], "Research")

        deleted = self.call("DeleteEntry", manual_id)
        self.assertTrue(deleted["ok"])
        entries = self.call("GetEntries", project["id"])["entries"]
        self.assertNotIn(manual_id, [e["id"] for e in entries])
        self.assertEqual(len(entries), 1)

        result = self.call("DeleteProject", project["id"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["snapshot"]["projects"], [])
        # Old entries remain readable through the archived project id.
        self.assertEqual(len(self.call("GetEntries", project["id"])["entries"]), 1)

    def test_timer_errors_and_validation_through_dispatch(self):
        p = self.call("AddProject", "P")["snapshot"]["projects"][0]
        t = self.call("AddTaskType", p["id"], "T")["snapshot"]["projects"][0]["task_types"][0]
        result = self.call("StopTimer")
        self.assertFalse(result["ok"])
        self.assertIn("No timer is running", result["error"])
        result = self.call("StartTimer", "", p["id"], t["id"], 0.0)
        self.assertFalse(result["ok"])
        result = self.call("StartTimer", "Valid", p["id"], t["id"], 0.0)
        self.assertTrue(result["ok"])
        result = self.call("StartTimer", "Again", p["id"], t["id"], 0.0)
        self.assertFalse(result["ok"])
        self.assertIn("already running", result["error"])
        result = self.call("DeleteTaskType", t["id"])
        self.assertFalse(result["ok"])
        self.assertIn("Stop the running timer", result["error"])

    def test_dashboard_and_entries_edge_cases(self):
        result = self.call("GetDashboard", "quarter", 0)
        self.assertFalse(result["ok"])
        self.assertIn("Invalid dashboard period", result["error"])
        result = self.call("GetDashboard", "week", "not-an-int")
        self.assertFalse(result["ok"])
        result = self.call("GetEntries", "missing-project")
        self.assertTrue(result["ok"])
        self.assertEqual(result["entries"], [])
        self.assertEqual(self.service.dispatch("UnknownMethod", []), json.dumps({"ok": False, "error": "Unknown method: UnknownMethod"}))
        self.assertFalse(self.call("AddProject")["ok"])
        self.assertIn("Invalid arguments", self.call("AddProject")["error"])
        result = self.call("RenameProject", "only-one-arg")
        self.assertFalse(result["ok"])
        self.assertIn("Invalid arguments", result["error"])
        result = self.call("GetDashboard", "day")
        self.assertFalse(result["ok"])
        self.assertIn("Invalid arguments", result["error"])

    def test_week_start_setting_through_dispatch(self):
        p = self.call("AddProject", "P")["snapshot"]["projects"][0]
        t = self.call("AddTaskType", p["id"], "T")["snapshot"]["projects"][0]["task_types"][0]
        entry = self.call(
            "AddManualEntry", "Late Sunday", p["id"], t["id"],
            stamp(2026, 12, 13, 23),   # Sun Dec 13 23:00 UTC
            stamp(2026, 12, 14, 1),    # Mon Dec 14 01:00 UTC
        )
        self.assertTrue(entry["ok"])
        before_entries = self.call("GetEntries", "")["entries"]

        # Default Saturday: Sun Dec 20 is in the week Dec 19 - Dec 25.
        default_report = self.call("GetDashboard", "week", 0)
        self.assertTrue(default_report["ok"])
        self.assertEqual(default_report["report"]["total_seconds"], 0)
        previous_week = self.call("GetDashboard", "week", -1)
        self.assertEqual(previous_week["report"]["total_seconds"], 2 * 3600)

        changed = self.call("SetWeekStart", "monday")
        self.assertTrue(changed["ok"])
        self.assertEqual(changed["snapshot"]["settings"]["week_start"], "monday")
        self.assertEqual(self.call("GetSnapshot")["settings"]["week_start"], "monday")
        monday_report = self.call("GetDashboard", "week", 0)
        self.assertEqual(monday_report["report"]["total_seconds"], 3600)
        self.assertEqual(monday_report["report"]["range_start"], stamp(2026, 12, 14))

        invalid = self.call("SetWeekStart", "notaday")
        self.assertFalse(invalid["ok"])
        self.assertIn("week start", invalid["error"].lower())
        self.assertEqual(self.call("GetSnapshot")["settings"]["week_start"], "monday")
        # Existing entry data is unchanged by the setting.
        self.assertEqual(self.call("GetEntries", "")["entries"], before_entries)

    def test_dashboard_aggregates_merged_other_device_data(self):
        p = self.call("AddProject", "Local")["snapshot"]["projects"][0]
        t = self.call("AddTaskType", p["id"], "Type")["snapshot"]["projects"][0]["task_types"][0]
        self.assertTrue(self.call(
            "AddManualEntry", "Local task", p["id"], t["id"],
            self.now[0] - 3600, self.now[0] - 1800,
        )["ok"])
        now = self.now[0]
        remote_doc = {
            "schema": 1,
            "device_id": "other-device",
            "month": "2026-12",
            "projects": [{"id": "rp", "name": "Remote", "created_at": now, "updated_at": now, "deleted": False}],
            "task_types": [{"id": "rt", "project_id": "rp", "name": "Remote type", "created_at": now, "updated_at": now, "deleted": False}],
            "entries": [{
                "id": "re", "project_id": "rp", "task_type_id": "rt", "task_name": "Remote task",
                "start_ts": now - 7200, "end_ts": now - 5400, "source": "timer",
                "created_at": now, "updated_at": now, "deleted": False,
            }],
        }
        self.assertTrue(self.service.store.merge_backup_docs([remote_doc]))
        report = self.call("GetDashboard", "day", 0)
        self.assertTrue(report["ok"])
        self.assertEqual(report["report"]["total_seconds"], 1800 + 1800)
        self.assertEqual(
            {row["name"]: row["seconds"] for row in report["report"]["by_project"]},
            {"Local": 1800, "Remote": 1800},
        )

    def test_github_methods_validation_immediate(self):
        result = self.call("StartGitHubLogin", "  ")
        self.assertFalse(result["ok"])
        self.assertIn("Client ID", result["error"])
        result = self.call("CreateOrConnectRepo", "my-data")
        self.assertFalse(result["ok"])
        self.assertIn("Connect GitHub first", result["error"])
        result = self.call("SyncNow")
        self.assertFalse(result["ok"])
        self.assertIn("Connect GitHub", result["error"])

        result = self.call("StartGitHubLogin", "cid-123")
        self.assertTrue(result["ok"])
        snap = self.call("GetSnapshot")
        self.assertEqual(snap["github"]["client_id"], "cid-123")
        self.assertEqual(snap["github"]["login_status"], "starting")
        self.assertEqual(snap["sync"]["state"], "not_connected")

        result = self.call("CancelGitHubLogin")
        self.assertTrue(result["ok"])
        self.assertEqual(self.call("GetSnapshot")["github"]["login_status"], "idle")

        result = self.call("DisconnectGitHub")
        self.assertTrue(result["ok"])
        self.assertEqual(self.call("GetSnapshot")["github"]["client_id"], "cid-123")

    def test_cloud_provider_selection_and_google_login_validation(self):
        result = self.call("SetCloudProvider", "google_drive")
        self.assertTrue(result["ok"])
        self.assertEqual(result["snapshot"]["cloud_provider"], "google_drive")
        self.assertEqual(result["snapshot"]["cloud"]["provider"], "google_drive")
        self.assertEqual(result["snapshot"]["settings"]["cloud_provider"], "google_drive")

        result = self.call("StartCloudLogin", "google_drive", "", "")
        self.assertFalse(result["ok"])
        self.assertIn("Client ID", result["error"])
        result = self.call("StartCloudLogin", "google_drive", "google-cid", "")
        self.assertFalse(result["ok"])
        self.assertIn("client secret", result["error"])

        result = self.call("StartCloudLogin", "google_drive", "google-cid", "google-secret")
        self.assertTrue(result["ok"])
        self.assertEqual(self.google_client.configured, ("google-cid", "google-secret"))
        snap = self.call("GetSnapshot")
        self.assertEqual(snap["google_drive"]["client_id"], "google-cid")
        self.assertEqual(snap["google_drive"]["login_status"], "starting")
        self.assertNotIn("google-secret", json.dumps(snap))

        self.assertTrue(self.call("CancelCloudLogin", "google_drive")["ok"])
        self.assertEqual(self.call("GetSnapshot")["google_drive"]["login_status"], "idle")
        self.assertTrue(self.call("DisconnectCloud", "google_drive")["ok"])
        self.assertIsNone(self.call("GetSnapshot")["google_drive"]["repo"])
        self.assertFalse(self.call("SetCloudProvider", "invalid")["ok"])

        self.call("SetCloudProvider", "github")
        self.assertEqual(self.call("GetSnapshot")["cloud_provider"], "github")

    def test_countdown_mode_start_cancel_and_expiration(self):
        snap = self.call("GetSnapshot")
        self.assertEqual(snap["mode"], "time_tracker")
        self.assertIsNone(snap["countdown"])

        # Invalid input must not implicitly change modes.
        result = self.call("StartCountdown", 0)
        self.assertFalse(result["ok"])
        self.assertEqual(self.call("GetSnapshot")["mode"], "time_tracker")

        result = self.call("SetMode", "timer")
        self.assertTrue(result["ok"])
        self.assertEqual(result["snapshot"]["mode"], "timer")

        result = self.call("StartCountdown", 60)
        self.assertTrue(result["ok"])
        countdown = result["snapshot"]["countdown"]
        self.assertEqual(countdown["duration_ts"], 60)
        self.assertEqual(countdown["end_ts"], self.now[0] + 60)
        self.assertEqual(result["snapshot"]["mode"], "timer")
        self.assertFalse(self.call("SetMode", "time_tracker")["ok"])

        self.now[0] += 59
        self.assertIsNotNone(self.call("GetSnapshot")["countdown"])
        self.now[0] += 1
        self.assertIsNone(self.call("GetSnapshot")["countdown"])
        self.assertTrue(self.call("SetMode", "time_tracker")["ok"])

        # Starting directly from tracking mode selects Timer mode.
        result = self.call("StartCountdown", 30)
        self.assertTrue(result["ok"])
        self.assertEqual(result["snapshot"]["mode"], "timer")
        result = self.call("StartTimer", "", "", "", 0)
        self.assertFalse(result["ok"])
        self.assertIn("Switch to Time Tracker mode", result["error"])
        result = self.call("CancelCountdown")
        self.assertTrue(result["ok"])
        self.assertIsNone(result["snapshot"]["countdown"])

    def test_connected_initial_state_and_keyring_error(self):
        now = self.now[0]
        self.tokens.save({
            "access_token": "a",
            "refresh_token": "r",
            "access_expires_at": now + 3600,
            "refresh_expires_at": now + 100000,
        })
        self.service.store.update_github_config(login="octocat")
        self.service.store.set_repo({"owner": "octocat", "name": "data", "full_name": "octocat/data", "branch": "main"})
        service2 = TimeTrackerService(
            self.tmp.name,
            tz=UTC,
            clock=lambda: self.now[0],
            token_store=self.tokens,
            enable_extension=False,
            start_worker=False,
            default_client_id="",
        )
        self.addCleanup(service2.cloud.stop)
        snap = json.loads(service2.dispatch("GetSnapshot", []))
        self.assertTrue(snap["github"]["connected"])
        self.assertEqual(snap["github"]["login"], "octocat")
        self.assertEqual(snap["github"]["login_status"], "connected")
        self.assertEqual(snap["github"]["repo"]["full_name"], "octocat/data")
        self.assertEqual(snap["sync"]["state"], "pending")
        self.assertEqual(snap["sync"]["label"], "Sync pending")

    def test_missing_keyring_token_store_reports_error(self):
        class BrokenStore:
            def load(self):
                from gnome_time_tracker.tokens import TokenStoreError
                raise TokenStoreError("Keyring is locked")

            def save(self, tokens):
                raise AssertionError("not called")

            def clear(self):
                raise AssertionError("not called")

        service = TimeTrackerService(
            self.tmp.name,
            tz=UTC,
            clock=lambda: self.now[0],
            token_store=BrokenStore(),
            enable_extension=False,
            start_worker=False,
        )
        self.addCleanup(service.cloud.stop)
        snap = json.loads(service.dispatch("GetSnapshot", []))
        self.assertFalse(snap["github"]["connected"])
        self.assertEqual(snap["github"]["login_status"], "error")
        self.assertIn("Keyring is locked", snap["github"]["login_error"])


if __name__ == "__main__":
    unittest.main()
