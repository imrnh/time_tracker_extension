from __future__ import annotations

import os
import stat
import tempfile
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from gnome_time_tracker.store import Store, StoreError, get_local_tz

UTC = ZoneInfo("UTC")


def stamp(year, month, day, hour=0, minute=0, second=0, tz=UTC):
    return datetime(year, month, day, hour, minute, second, tzinfo=tz).timestamp()


class StoreTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # Sunday, December 20, 2026, 12:00 UTC
        self.now = [stamp(2026, 12, 20, 12, 0)]
        self.store = Store(self.tmp.name, tz=UTC, clock=lambda: self.now[0])

    def add_project_with_type(self, project="Thesis", task_type="Writing"):
        p = self.store.add_project(project)
        t = self.store.add_task_type(p["id"], task_type)
        return p, t


class ProjectAndTaskTypeTests(StoreTestBase):
    def test_hierarchy_validation_and_duplicates(self):
        p1, t1 = self.add_project_with_type("Thesis", "Writing")
        p2 = self.store.add_project("Work")
        t2 = self.store.add_task_type(p2["id"], "Writing")  # same type name, other project

        self.assertNotEqual(p1["id"], p2["id"])
        self.assertNotEqual(t1["id"], t2["id"])
        nested = self.store.active_projects_nested()
        self.assertEqual([p["name"] for p in nested], ["Thesis", "Work"])
        self.assertEqual(nested[0]["task_types"][0]["name"], "Writing")

        with self.assertRaisesRegex(StoreError, "already exists"):
            self.store.add_project("  thesis ")
        with self.assertRaisesRegex(StoreError, "already has a task type"):
            self.store.add_task_type(p1["id"], "writing")
        with self.assertRaisesRegex(StoreError, "required"):
            self.store.add_project("   ")
        with self.assertRaisesRegex(StoreError, "120"):
            self.store.add_project("x" * 121)
        with self.assertRaisesRegex(StoreError, "active project"):
            self.store.add_task_type("missing", "Writing")

    def test_rename_and_delete_project_tombstones_task_types(self):
        p, t = self.add_project_with_type()
        self.now[0] += 10
        self.store.rename_project(p["id"], "Research")
        self.assertEqual(self.store.active_projects_nested()[0]["name"], "Research")
        self.now[0] += 10
        self.store.rename_task_type(t["id"], "Reading")

        # Renaming the same record to a different case is allowed.
        self.store.rename_project(p["id"], "research")
        self.assertEqual(self.store.active_projects_nested()[0]["name"], "research")
        # A different project cannot take the same folded name.
        other = self.store.add_project("Other")
        with self.assertRaisesRegex(StoreError, "already exists"):
            self.store.rename_project(other["id"], "RESEARCH")

        self.now[0] += 10
        self.store.delete_project(p["id"])
        self.assertEqual([x["name"] for x in self.store.active_projects_nested()], ["Other"])
        project_record = next(x for x in self.store.state["projects"] if x["id"] == p["id"])
        type_record = next(x for x in self.store.state["task_types"] if x["id"] == t["id"])
        self.assertTrue(project_record["deleted"])
        self.assertTrue(type_record["deleted"])
        with self.assertRaisesRegex(StoreError, "active project"):
            self.store.add_task_type(p["id"], "New")
        # A new project can reuse the archived name.
        new_p = self.store.add_project("Research")
        self.assertNotEqual(new_p["id"], p["id"])

    def test_delete_task_type_guard_for_running_timer(self):
        p, t = self.add_project_with_type()
        self.store.start_timer("Chapter 1", p["id"], t["id"], 0)
        with self.assertRaisesRegex(StoreError, "Stop the running timer"):
            self.store.delete_task_type(t["id"])
        with self.assertRaisesRegex(StoreError, "Stop the running timer"):
            self.store.delete_project(p["id"])
        self.store.stop_timer()
        self.store.delete_task_type(t["id"])
        self.assertEqual(self.store.active_projects_nested()[0]["task_types"], [])


class TimerAndEntryTests(StoreTestBase):
    def test_start_stop_timer_persists_and_marks_sync(self):
        p, t = self.add_project_with_type()
        # Project creation already marks sync pending; clear it to observe timer start.
        with self.store.lock:
            self.store.state["sync_pending"] = False
        version = self.store.data_version

        self.store.start_timer("Chapter 1", p["id"], t["id"], 0)
        active = self.store.get_active()
        self.assertEqual(active["start_ts"], self.now[0])
        self.assertFalse(self.store.state["sync_pending"], "starting a timer must not upload")
        self.assertEqual(self.store.data_version, version)

        self.now[0] += 65
        entry = self.store.stop_timer()
        self.assertEqual(entry["start_ts"], active["start_ts"])
        self.assertEqual(entry["end_ts"] - entry["start_ts"], 65)
        self.assertEqual(entry["source"], "timer")
        self.assertIsNone(self.store.get_active())
        self.assertTrue(self.store.state["sync_pending"])
        self.assertGreater(self.store.data_version, version)

        # Restart: state survives and entry is listed.
        restarted = Store(self.tmp.name, tz=UTC, clock=lambda: self.now[0])
        self.assertEqual(len(restarted.get_entries(p["id"])), 1)
        self.assertIsNone(restarted.get_active())

        # File is private.
        mode = stat.S_IMODE(os.stat(os.path.join(self.tmp.name, "data.json")).st_mode)
        self.assertEqual(mode, 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.tmp.name).st_mode), 0o700)

    def test_timer_start_rules_and_immediate_stop(self):
        p, t = self.add_project_with_type()
        with self.assertRaisesRegex(StoreError, "future"):
            self.store.start_timer("X", p["id"], t["id"], self.now[0] + 100)
        self.store.start_timer("X", p["id"], t["id"], self.now[0] - 30)
        with self.assertRaisesRegex(StoreError, "already running"):
            self.store.start_timer("Y", p["id"], t["id"], 0)
        self.now[0] += 5
        entry = self.store.stop_timer()
        self.assertEqual(entry["end_ts"] - entry["start_ts"], 35)
        with self.assertRaisesRegex(StoreError, "No timer is running"):
            self.store.stop_timer()

        self.store.start_timer("Instant", p["id"], t["id"], 0)
        entry = self.store.stop_timer()  # no clock advance
        self.assertEqual(entry["end_ts"] - entry["start_ts"], 1.0)

    def test_task_type_must_belong_to_project(self):
        p1, t1 = self.add_project_with_type("A", "TypeA")
        p2, t2 = self.add_project_with_type("B", "TypeB")
        with self.assertRaisesRegex(StoreError, "does not belong"):
            self.store.start_timer("X", p1["id"], t2["id"], 0)
        with self.assertRaisesRegex(StoreError, "does not belong"):
            self.store.add_manual_entry("X", p1["id"], t2["id"], self.now[0] - 100, self.now[0] - 10)

    def test_manual_entry_update_delete(self):
        p, t = self.add_project_with_type()
        start = self.now[0] - 3600
        entry = self.store.add_manual_entry("Draft", p["id"], t["id"], start, start + 1800)
        self.assertEqual(entry["source"], "manual")
        entries = self.store.get_entries(p["id"])
        self.assertEqual(len(entries), 1)
        row = entries[0]
        self.assertEqual(row["project_name"], "Thesis")
        self.assertEqual(row["task_type_name"], "Writing")
        self.assertEqual(row["duration"], 1800)

        self.now[0] += 5
        updated = self.store.update_entry(entry["id"], "Draft 2", p["id"], t["id"], start, start + 2400)
        self.assertEqual(updated["source"], "manual")
        self.assertEqual(updated["task_name"], "Draft 2")
        self.assertGreater(updated["updated_at"], entry["updated_at"])

        self.store.delete_entry(entry["id"])
        self.assertEqual(self.store.get_entries(p["id"]), [])
        with self.assertRaisesRegex(StoreError, "Entry not found"):
            self.store.update_entry(entry["id"], "Again", p["id"], t["id"], start, start + 10)

    def test_manual_entry_validation(self):
        p, t = self.add_project_with_type()
        now = self.now[0]
        with self.assertRaisesRegex(StoreError, "required"):
            self.store.add_manual_entry("  ", p["id"], t["id"], now - 10, now)
        with self.assertRaisesRegex(StoreError, "after the start"):
            self.store.add_manual_entry("X", p["id"], t["id"], now - 10, now - 20)
        with self.assertRaisesRegex(StoreError, "after the start"):
            self.store.add_manual_entry("X", p["id"], t["id"], now - 10, now - 10)
        with self.assertRaisesRegex(StoreError, "future"):
            self.store.add_manual_entry("X", p["id"], t["id"], now - 10, now + 60)
        with self.assertRaisesRegex(StoreError, "valid"):
            self.store.add_manual_entry("X", p["id"], t["id"], float("nan"), now)

    def test_archived_project_and_type_stay_in_old_entries(self):
        p, t = self.add_project_with_type("Old", "OldType")
        now = self.now[0]
        self.store.add_manual_entry("Past", p["id"], t["id"], now - 600, now - 300)
        self.store.delete_project(p["id"])
        entries = self.store.get_entries(p["id"])
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["project_name"], "Old")
        self.assertEqual(entries[0]["task_type_name"], "OldType")
        # Reports still include archived items.
        report = self.store.compute_report("day", 0)
        self.assertEqual(report["total_seconds"], 300)
        self.assertEqual(report["by_project"][0]["name"], "Old")
        self.assertEqual(report["by_type"][0]["task_type_name"], "OldType")


class GetEntriesWindowTests(StoreTestBase):
    def setUp(self):
        super().setUp()
        self.p1, self.t1 = self.add_project_with_type("Thesis", "Writing")
        self.p2, self.t2 = self.add_project_with_type("Work", "Meetings")
        # Today is 2026-12-20 UTC, so the cutoff (local midnight 29 days
        # before today) is 2026-11-21 00:00 UTC.
        self.cutoff = stamp(2026, 11, 21)

    def add(self, task, p, t, start, end):
        return self.store.add_manual_entry(task, p["id"], t["id"], start, end)

    def test_empty_project_id_returns_all_projects_newest_first(self):
        self.add("Older", self.p1, self.t1, self.cutoff + 100, self.cutoff + 200)
        self.add("Newer", self.p2, self.t2, self.now[0] - 200, self.now[0] - 100)
        entries = self.store.get_entries("")
        self.assertEqual([e["task_name"] for e in entries], ["Newer", "Older"])
        self.assertEqual({e["project_id"] for e in entries}, {self.p1["id"], self.p2["id"]})

    def test_exact_30_day_boundary(self):
        # Starting exactly at local midnight 29 days ago is inside the window.
        self.add("At cutoff", self.p1, self.t1, self.cutoff, self.cutoff + 60)
        # Starting one second earlier is outside, even though it ends inside.
        self.add("Too early", self.p1, self.t1, self.cutoff - 1, self.cutoff + 59)
        self.add("Today", self.p1, self.t1, self.now[0] - 60, self.now[0] - 10)
        entries = self.store.get_entries("")
        self.assertEqual([e["task_name"] for e in entries], ["Today", "At cutoff"])

    def test_older_entries_are_excluded_in_both_modes(self):
        self.add("Recent", self.p1, self.t1, self.now[0] - 100, self.now[0] - 50)
        self.add("Ancient", self.p1, self.t1, stamp(2026, 11, 20, 23), stamp(2026, 11, 21, 0, 30))
        self.assertEqual([e["task_name"] for e in self.store.get_entries(self.p1["id"])], ["Recent"])
        self.assertEqual([e["task_name"] for e in self.store.get_entries("")], ["Recent"])

    def test_project_filter_and_archived_projects(self):
        self.add("P1", self.p1, self.t1, self.now[0] - 300, self.now[0] - 200)
        self.add("P2", self.p2, self.t2, self.now[0] - 100, self.now[0] - 50)
        self.store.delete_project(self.p2["id"])
        self.assertEqual([e["task_name"] for e in self.store.get_entries(self.p1["id"])], ["P1"])
        archived = self.store.get_entries(self.p2["id"])
        self.assertEqual([e["task_name"] for e in archived], ["P2"])
        self.assertEqual(archived[0]["project_name"], "Work")
        self.assertEqual(len(self.store.get_entries("")), 2)

    def test_future_entries_are_excluded(self):
        self.add("Now", self.p1, self.t1, self.now[0] - 100, self.now[0] - 50)
        with self.store.lock:
            self.store.state["entries"].append({
                "id": "future-entry",
                "project_id": self.p1["id"],
                "task_type_id": self.t1["id"],
                "task_name": "Future",
                "start_ts": self.now[0] + 3600,
                "end_ts": self.now[0] + 7200,
                "source": "manual",
                "created_at": self.now[0],
                "updated_at": self.now[0],
                "deleted": False,
            })
        self.assertEqual([e["task_name"] for e in self.store.get_entries("")], ["Now"])

    def test_cutoff_uses_store_timezone(self):
        ny = ZoneInfo("America/New_York")
        with tempfile.TemporaryDirectory() as tmp:
            now = stamp(2026, 12, 20, 12)  # Dec 20 07:00 EST
            store = Store(tmp, tz=ny, clock=lambda: now)
            p = store.add_project("TZ")
            t = store.add_task_type(p["id"], "Test")
            # Local midnight 29 days before Dec 20 EST is Nov 21 00:00 EST
            # = Nov 21 05:00 UTC.
            store.add_manual_entry("In", p["id"], t["id"], stamp(2026, 11, 21, 5), stamp(2026, 11, 21, 6))
            store.add_manual_entry("Out", p["id"], t["id"], stamp(2026, 11, 21, 4, 59, 59), stamp(2026, 11, 21, 5, 59, 59))
            names = [e["task_name"] for e in store.get_entries("")]
            self.assertEqual(names, ["In"])


class ReportTests(StoreTestBase):
    def setUp(self):
        super().setUp()
        self.p1, self.t1 = self.add_project_with_type("Thesis", "Writing")
        self.t1b = self.store.add_task_type(self.p1["id"], "Research")
        self.p2, self.t2 = self.add_project_with_type("Work", "Meetings")
        self.p3, self.t3 = self.add_project_with_type("Alpha", "Admin")

    def add(self, task, p, t, start, end):
        return self.store.add_manual_entry(task, p["id"], t["id"], start, end)

    def test_day_boundaries_and_midnight_split(self):
        # Dec 19 23:00 -> Dec 20 01:00 UTC
        self.add("Overnight", self.p1, self.t1, stamp(2026, 12, 19, 23), stamp(2026, 12, 20, 1))
        # Dec 20 09:00 -> 10:30
        self.add("Morning", self.p1, self.t1, stamp(2026, 12, 20, 9), stamp(2026, 12, 20, 10, 30))
        # Dec 20 10:00 -> 11:00, second project
        self.add("Sync", self.p2, self.t2, stamp(2026, 12, 20, 10), stamp(2026, 12, 20, 11))
        # Dec 20 07:00 -> 07:00:40, third project (sorting / small duration)
        self.add("Mail", self.p3, self.t3, stamp(2026, 12, 20, 7), stamp(2026, 12, 20, 7, 0, 40))

        today = self.store.compute_report("day", 0)
        self.assertEqual(today["label"], "Sun, Dec 20, 2026")
        self.assertEqual(today["period"], "day")
        self.assertEqual(today["total_seconds"], 3600 + 5400 + 3600 + 40)
        self.assertEqual(today["by_project"][0]["name"], "Thesis")
        self.assertEqual(today["by_project"][0]["seconds"], 3600 + 5400)
        self.assertEqual(today["by_project"][1]["name"], "Work")
        self.assertEqual(today["by_project"][2]["name"], "Alpha")
        by_type = {(r["project_name"], r["task_type_name"]): r["seconds"] for r in today["by_type"]}
        self.assertEqual(by_type[("Thesis", "Writing")], 9000)
        self.assertEqual(by_type[("Work", "Meetings")], 3600)
        self.assertEqual(by_type[("Alpha", "Admin")], 40)

        yesterday = self.store.compute_report("day", -1)
        self.assertEqual(yesterday["label"], "Sat, Dec 19, 2026")
        self.assertEqual(yesterday["total_seconds"], 3600)
        tomorrow = self.store.compute_report("day", 1)
        self.assertEqual(tomorrow["label"], "Mon, Dec 21, 2026")
        self.assertEqual(tomorrow["total_seconds"], 0)
        self.assertEqual(tomorrow["by_project"], [])

    def test_fractional_entries_are_rounded_after_grouping(self):
        # Rounding each entry independently would produce 2 seconds here.
        # The contract rounds the accumulated project/task-type totals instead.
        self.add("Fraction A", self.p1, self.t1, self.now[0] - 10, self.now[0] - 9.4)
        self.add("Fraction B", self.p1, self.t1, self.now[0] - 8, self.now[0] - 7.4)

        report = self.store.compute_report("day", 0)
        self.assertEqual(report["by_project"][0]["seconds"], 1)
        self.assertEqual(report["by_type"][0]["seconds"], 1)
        self.assertEqual(report["total_seconds"], 1)

        # Exact halves use conventional half-up rounding, not banker's rounding.
        self.store.delete_entry(self.store.state["entries"][0]["id"])
        self.store.delete_entry(self.store.state["entries"][1]["id"])
        self.add("Half", self.p1, self.t1, self.now[0] - 10, self.now[0] - 7.5)
        report = self.store.compute_report("day", 0)
        self.assertEqual(report["by_project"][0]["seconds"], 3)
        self.assertEqual(report["total_seconds"], 3)

    def test_week_defaults_to_saturday_and_can_change_start_day(self):
        # Sunday Dec 13 23:00 -> Monday Dec 14 01:00: one hour in each week.
        self.add("Late", self.p1, self.t1, stamp(2026, 12, 13, 23), stamp(2026, 12, 14, 1))
        # Wednesday Dec 16 09:00 -> 10:00
        self.add("Midweek", self.p1, self.t1b, stamp(2026, 12, 16, 9), stamp(2026, 12, 16, 10))
        # Sunday Dec 20 11:00 -> 12:00 (today, a Sunday)
        self.add("Today", self.p2, self.t2, stamp(2026, 12, 20, 11), stamp(2026, 12, 20, 12))
        original_entry_ids = [e["id"] for e in self.store.state["entries"]]

        # Default is Saturday: Sunday Dec 20 belongs to Sat Dec 19 - Fri Dec 25.
        self.assertEqual(self.store.state["week_start"], "saturday")
        this_week = self.store.compute_report("week", 0)
        self.assertEqual(this_week["label"], "Dec 19 \u2013 Dec 25, 2026")
        self.assertEqual(this_week["range_start"], stamp(2026, 12, 19))
        self.assertEqual(this_week["range_end"], stamp(2026, 12, 26))
        self.assertEqual(this_week["total_seconds"], 3600)

        last_week = self.store.compute_report("week", -1)
        self.assertEqual(last_week["label"], "Dec 12 \u2013 Dec 18, 2026")
        self.assertEqual(last_week["range_start"], stamp(2026, 12, 12))
        self.assertEqual(last_week["total_seconds"], 3600 * 3)
        next_week = self.store.compute_report("week", 1)
        self.assertEqual(next_week["label"], "Dec 26, 2026 \u2013 Jan 1, 2027")
        self.assertEqual(next_week["total_seconds"], 0)

        # Changing the week start only changes weekly grouping, never entries.
        self.assertEqual(self.store.set_week_start("monday"), "monday")
        self.assertEqual([e["id"] for e in self.store.state["entries"]], original_entry_ids)
        monday_week = self.store.compute_report("week", 0)
        self.assertEqual(monday_week["label"], "Dec 14 \u2013 Dec 20, 2026")
        self.assertEqual(monday_week["range_start"], stamp(2026, 12, 14))
        self.assertEqual(monday_week["range_end"], stamp(2026, 12, 21))
        self.assertEqual(monday_week["total_seconds"], 3600 * 3)
        types = {(r["project_name"], r["task_type_name"]): r["seconds"] for r in monday_week["by_type"]}
        self.assertEqual(types[("Thesis", "Writing")], 3600)
        self.assertEqual(types[("Thesis", "Research")], 3600)
        self.assertEqual(types[("Work", "Meetings")], 3600)
        last_monday = self.store.compute_report("week", -1)
        self.assertEqual(last_monday["label"], "Dec 7 \u2013 Dec 13, 2026")
        self.assertEqual(last_monday["total_seconds"], 3600)
        next_monday = self.store.compute_report("week", 1)
        self.assertEqual(next_monday["label"], "Dec 21 \u2013 Dec 27, 2026")
        self.assertEqual(next_monday["total_seconds"], 0)

        # Any weekday is accepted (case-insensitive / common abbreviation).
        self.assertEqual(self.store.set_week_start("SUN"), "sunday")
        sunday_week = self.store.compute_report("week", 0)
        self.assertEqual(sunday_week["label"], "Dec 20 \u2013 Dec 26, 2026")
        self.assertEqual(sunday_week["range_start"], stamp(2026, 12, 20))
        self.assertEqual(sunday_week["total_seconds"], 3600)
        with self.assertRaises(StoreError):
            self.store.set_week_start("funday")
        self.assertEqual(self.store.state["week_start"], "sunday")

        # Setting persists across restart.
        restarted = Store(self.tmp.name, tz=UTC, clock=lambda: self.now[0])
        self.assertEqual(restarted.state["week_start"], "sunday")

    def test_month_year_and_cross_year_week_labels(self):
        # Nov 30 23:30 -> Dec 1 00:30: 30 min in each month.
        self.add("MonthEdge", self.p1, self.t1, stamp(2026, 11, 30, 23, 30), stamp(2026, 12, 1, 0, 30))
        # Dec 31 2025 23:30 -> Jan 1 2026 00:30: 30 min in each year.
        self.add("YearEdge", self.p2, self.t2, stamp(2025, 12, 31, 23, 30), stamp(2026, 1, 1, 0, 30))

        dec = self.store.compute_report("month", 0)
        self.assertEqual(dec["label"], "December 2026")
        self.assertEqual(dec["total_seconds"], 30 * 60)  # only MonthEdge's Dec 1 share
        nov = self.store.compute_report("month", -1)
        self.assertEqual(nov["label"], "November 2026")
        self.assertEqual(nov["total_seconds"], 30 * 60)
        jan = self.store.compute_report("month", -11)
        self.assertEqual(jan["label"], "January 2026")
        self.assertEqual(jan["total_seconds"], 30 * 60)  # YearEdge's Jan 1 share

        year_2026 = self.store.compute_report("year", 0)
        self.assertEqual(year_2026["label"], "2026")
        self.assertEqual(year_2026["total_seconds"], 30 * 60 * 3)  # full MonthEdge (60m) + Jan share
        year_2025 = self.store.compute_report("year", -1)
        self.assertEqual(year_2025["label"], "2025")
        self.assertEqual(year_2025["total_seconds"], 30 * 60)  # YearEdge's Dec 31 share

        # Cross-year week label.
        old_now = self.now[0]
        self.now[0] = stamp(2026, 1, 1, 12)
        week = self.store.compute_report("week", 0)
        # Default Saturday start: Sunday Jan 1 is in Sat Dec 27 - Fri Jan 2.
        self.assertEqual(week["label"], "Dec 27, 2025 \u2013 Jan 2, 2026")
        self.now[0] = old_now

        with self.assertRaisesRegex(StoreError, "Invalid dashboard period"):
            self.store.compute_report("quarter", 0)

    def test_timezone_aware_local_boundaries(self):
        ny = ZoneInfo("America/New_York")
        with tempfile.TemporaryDirectory() as tmp:
            now = stamp(2026, 12, 20, 12)  # 07:00 EST
            store = Store(tmp, tz=ny, clock=lambda: now)
            p = store.add_project("TZ")
            t = store.add_task_type(p["id"], "Test")
            # 04:30 UTC = Dec 19 23:30 EST; 05:30 UTC = Dec 20 00:30 EST
            store.add_manual_entry("Late", p["id"], t["id"], stamp(2026, 12, 20, 4, 30), stamp(2026, 12, 20, 5, 30))
            today = store.compute_report("day", 0)
            self.assertEqual(today["label"], "Sun, Dec 20, 2026")
            self.assertEqual(today["total_seconds"], 30 * 60)
            yesterday = store.compute_report("day", -1)
            self.assertEqual(yesterday["total_seconds"], 30 * 60)
            week = store.compute_report("week", 0)
            self.assertEqual(week["range_start"], datetime(2026, 12, 19, tzinfo=ny).timestamp())
            self.assertEqual(week["range_end"], datetime(2026, 12, 26, tzinfo=ny).timestamp())
            store.set_week_start("monday")
            monday_week = store.compute_report("week", 0)
            self.assertEqual(monday_week["range_start"], datetime(2026, 12, 14, tzinfo=ny).timestamp())
            self.assertEqual(monday_week["range_end"], datetime(2026, 12, 21, tzinfo=ny).timestamp())

    def test_local_tz_helper_reads_tz_env(self):
        old = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "UTC"
            self.assertEqual(str(get_local_tz()), "UTC")
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old


class ModeAndCountdownTests(StoreTestBase):
    def test_default_state_and_old_data_loading(self):
        # Fresh store has defaults.
        self.assertEqual(self.store.state["mode"], "time_tracker")
        self.assertIsNone(self.store.state["countdown"])

        # Old data file without mode/countdown keys loads with defaults.
        old_data = {
            "schema": 1,
            "device_id": "old-device",
            "projects": [],
            "task_types": [],
            "entries": [],
            "active": None,
            "cloud_provider": "github",
            "github": {"client_id": "", "login": "", "repo": None},
            "google_drive": {"client_id": "", "login": "", "repo": None},
            "sync_pending": False,
            "last_sync_ts": 0.0,
            "last_sync_error": "",
            "extension_enabled_attempted": False,
        }
        import json
        with open(os.path.join(self.tmp.name, "data.json"), "w") as f:
            json.dump(old_data, f)
        store = Store(self.tmp.name, tz=UTC, clock=lambda: self.now[0])
        self.assertEqual(store.state["mode"], "time_tracker")
        self.assertIsNone(store.state["countdown"])

    def test_malformed_mode_and_countdown_are_reset(self):
        import json
        # Malformed mode.
        bad_mode = dict(self.store.state)
        bad_mode["mode"] = "invalid_mode"
        with open(os.path.join(self.tmp.name, "data.json"), "w") as f:
            json.dump(bad_mode, f)
        store = Store(self.tmp.name, tz=UTC, clock=lambda: self.now[0])
        self.assertEqual(store.state["mode"], "time_tracker")

        # Malformed countdown (not a dict).
        bad_cd = dict(store.state)
        bad_cd["countdown"] = "not-a-dict"
        with open(os.path.join(self.tmp.name, "data.json"), "w") as f:
            json.dump(bad_cd, f)
        store = Store(self.tmp.name, tz=UTC, clock=lambda: self.now[0])
        self.assertIsNone(store.state["countdown"])

        # Malformed countdown (missing/invalid fields).
        bad_cd2 = dict(store.state)
        bad_cd2["countdown"] = {"duration_ts": "x", "started_ts": 0, "end_ts": -1}
        with open(os.path.join(self.tmp.name, "data.json"), "w") as f:
            json.dump(bad_cd2, f)
        store = Store(self.tmp.name, tz=UTC, clock=lambda: self.now[0])
        self.assertIsNone(store.state["countdown"])

    def test_set_mode_guards(self):
        # Valid mode switch when idle.
        self.store.set_mode("timer")
        self.assertEqual(self.store.state["mode"], "timer")
        self.store.set_mode("time_tracker")
        self.assertEqual(self.store.state["mode"], "time_tracker")

        # Invalid mode.
        with self.assertRaisesRegex(StoreError, "Invalid mode"):
            self.store.set_mode("bogus")

        # Guard: active timer running.
        p, t = self.add_project_with_type()
        self.store.start_timer("Task", p["id"], t["id"], 0)
        with self.assertRaisesRegex(StoreError, "Stop the running timer before switching modes"):
            self.store.set_mode("timer")
        self.store.stop_timer()

        # Guard: countdown running.
        self.store.start_countdown(60)
        with self.assertRaisesRegex(StoreError, "Stop the running timer before switching modes"):
            self.store.set_mode("timer")
        self.store.cancel_countdown()

    def test_countdown_start_cancel(self):
        now = self.now[0]
        cd = self.store.start_countdown(300)
        self.assertEqual(cd["duration_ts"], 300)
        self.assertEqual(cd["started_ts"], now)
        self.assertEqual(cd["end_ts"], now + 300)
        self.assertEqual(self.store.get_countdown(), cd)

        # Cannot start another while one exists.
        with self.assertRaisesRegex(StoreError, "already running"):
            self.store.start_countdown(60)

        # Cannot start while active timer runs.
        p, t = self.add_project_with_type()
        self.store.cancel_countdown()
        self.store.start_timer("Task", p["id"], t["id"], 0)
        with self.assertRaisesRegex(StoreError, "Stop the running timer"):
            self.store.start_countdown(60)
        self.store.stop_timer()

        # Cancel clears it.
        self.store.start_countdown(300)
        self.store.cancel_countdown()
        self.assertIsNone(self.store.get_countdown())
        # Cancel when none exists is a no-op.
        self.store.cancel_countdown()

    def test_countdown_does_not_create_entries(self):
        p, t = self.add_project_with_type()
        self.store.start_countdown(300)
        self.assertEqual(self.store.get_entries(""), [])
        report = self.store.compute_report("day", 0)
        self.assertEqual(report["total_seconds"], 0)
        self.store.cancel_countdown()

    def test_countdown_expiration_at_exact_end(self):
        now = self.now[0]
        self.store.start_countdown(100)
        # Not yet expired.
        self.assertFalse(self.store.expire_countdown())
        self.assertIsNotNone(self.store.get_countdown())

        # Advance to exactly end_ts.
        self.now[0] = now + 100
        self.assertTrue(self.store.expire_countdown())
        self.assertIsNone(self.store.get_countdown())

        # Already expired: returns False.
        self.assertFalse(self.store.expire_countdown())

        # Expire when no countdown: returns False.
        self.assertFalse(self.store.expire_countdown())

    def test_countdown_validation(self):
        with self.assertRaisesRegex(StoreError, "not valid"):
            self.store.start_countdown(float("nan"))
        with self.assertRaisesRegex(StoreError, "not valid"):
            self.store.start_countdown(float("inf"))
        with self.assertRaisesRegex(StoreError, "not valid"):
            self.store.start_countdown("abc")
        with self.assertRaisesRegex(StoreError, "positive"):
            self.store.start_countdown(0)
        with self.assertRaisesRegex(StoreError, "positive"):
            self.store.start_countdown(-10)
        with self.assertRaisesRegex(StoreError, "7 days"):
            self.store.start_countdown(7 * 24 * 60 * 60 + 1)
        # Max is allowed.
        cd = self.store.start_countdown(7 * 24 * 60 * 60)
        self.assertEqual(cd["duration_ts"], 7 * 24 * 60 * 60)

    def test_mode_and_countdown_persistence(self):
        self.store.set_mode("timer")
        cd = self.store.start_countdown(300)

        # Restart: state survives.
        restarted = Store(self.tmp.name, tz=UTC, clock=lambda: self.now[0])
        self.assertEqual(restarted.state["mode"], "timer")
        self.assertEqual(restarted.get_countdown(), cd)

        # Cancel persists.
        restarted.cancel_countdown()
        restarted2 = Store(self.tmp.name, tz=UTC, clock=lambda: self.now[0])
        self.assertIsNone(restarted2.get_countdown())

    def test_export_backup_excludes_countdown(self):
        self.store.start_countdown(300)
        exported = self.store.export_backup()
        self.assertNotIn("countdown", exported)
        self.assertNotIn("mode", exported)
        self.assertNotIn("active", exported)


class BackupMergeTests(StoreTestBase):
    def test_export_excludes_active_and_merges_newest(self):
        p, t = self.add_project_with_type()
        now = self.now[0]
        entry = self.store.add_manual_entry("Task", p["id"], t["id"], now - 300, now - 200)
        self.store.start_timer("Active task", p["id"], t["id"], 0)
        exported = self.store.export_backup()
        self.assertNotIn("active", exported)
        self.assertNotIn("sync_pending", exported)
        self.assertEqual(exported["device_id"], self.store.state["device_id"])
        self.assertEqual(len(exported["entries"]), 1)

        with self.store.lock:
            self.store.state["sync_pending"] = False
            start_version = self.store.data_version

        # No changes: merge returns False, no pending/version bump.
        same = [exported]
        self.assertFalse(self.store.merge_backup_docs(same))
        self.assertFalse(self.store.state["sync_pending"])
        self.assertEqual(self.store.data_version, start_version)

        newer = now + 50
        remote = {
            "schema": 1,
            "device_id": "other-device",
            "projects": [
                # New project
                {"id": "rp1", "name": "Remote", "created_at": now, "updated_at": now, "deleted": False},
                # Older rename must lose
                {"id": p["id"], "name": "Old name", "created_at": p["created_at"], "updated_at": p["updated_at"], "deleted": False},
            ],
            "task_types": [
                {"id": "rt1", "project_id": "rp1", "name": "Remote type", "created_at": now, "updated_at": now, "deleted": False},
                # Newer tombstone for task type (local updated_at is earlier)
                {"id": t["id"], "project_id": p["id"], "name": "Writing", "created_at": t["created_at"], "updated_at": newer, "deleted": True},
            ],
            "entries": [
                {"id": "re1", "project_id": "rp1", "task_type_id": "rt1", "task_name": "Remote task", "start_ts": now - 500, "end_ts": now - 400, "source": "manual", "created_at": now, "updated_at": now, "deleted": False},
                # Newer edit to local entry from remote
                {"id": entry["id"], "project_id": p["id"], "task_type_id": t["id"], "task_name": "Edited remotely", "start_ts": now - 300, "end_ts": now - 150, "source": "manual", "created_at": now, "updated_at": newer, "deleted": False},
                # Older edit loses
                {"id": entry["id"], "project_id": p["id"], "task_type_id": t["id"], "task_name": "Stale", "start_ts": now - 300, "end_ts": now - 200, "source": "manual", "created_at": now, "updated_at": now - 1, "deleted": False},
            ],
        }
        self.assertTrue(self.store.merge_backup_docs([remote]))
        self.assertTrue(self.store.state["sync_pending"])
        self.assertGreater(self.store.data_version, start_version)

        project = next(x for x in self.store.state["projects"] if x["id"] == p["id"])
        self.assertEqual(project["name"], "Thesis")  # older remote rename ignored
        type_record = next(x for x in self.store.state["task_types"] if x["id"] == t["id"])
        self.assertTrue(type_record["deleted"])  # newer remote tombstone won
        local_entry = next(x for x in self.store.state["entries"] if x["id"] == entry["id"])
        self.assertEqual(local_entry["task_name"], "Edited remotely")
        self.assertAlmostEqual(local_entry["end_ts"], now - 150)
        # Remote project/type/entry were added.
        self.assertTrue(any(x["id"] == "rp1" for x in self.store.state["projects"]))
        self.assertTrue(any(x["id"] == "rt1" for x in self.store.state["task_types"]))
        self.assertTrue(any(x["id"] == "re1" for x in self.store.state["entries"]))
        # Active timer was not touched by merge.
        self.assertIsNotNone(self.store.get_active())

    def test_merge_tie_keeps_local_and_invalid_records_are_ignored(self):
        p, t = self.add_project_with_type()
        now = self.now[0]
        with self.store.lock:
            self.store.state["sync_pending"] = False
        remote = {
            "projects": [
                {"id": p["id"], "name": "TieRemote", "created_at": p["created_at"], "updated_at": p["updated_at"], "deleted": False},
                {"name": "missing-id"},
                "garbage",
            ],
            "task_types": [],
            "entries": [],
        }
        self.assertFalse(self.store.merge_backup_docs([remote]))
        project = next(x for x in self.store.state["projects"] if x["id"] == p["id"])
        self.assertEqual(project["name"], "Thesis")



class MonthlyBackupAndAggregationTests(StoreTestBase):
    def test_export_backup_docs_splits_by_utc_month(self):
        p, t = self.add_project_with_type()
        # 2026-11-30 23:30 UTC -> 2026-12-01 00:30 UTC: belongs to November.
        self.store.add_manual_entry(
            "Month edge", p["id"], t["id"],
            stamp(2026, 11, 30, 23, 30), stamp(2026, 12, 1, 0, 30),
        )
        self.store.add_manual_entry(
            "December", p["id"], t["id"],
            stamp(2026, 12, 5, 9), stamp(2026, 12, 5, 10),
        )
        docs = self.store.export_backup_docs()
        self.assertEqual(sorted(docs), ["2026-11", "2026-12"])
        self.assertEqual([e["task_name"] for e in docs["2026-11"]["entries"]], ["Month edge"])
        self.assertEqual([e["task_name"] for e in docs["2026-12"]["entries"]], ["December"])
        for month, doc in docs.items():
            self.assertEqual(doc["month"], month)
            self.assertEqual(doc["device_id"], self.store.state["device_id"])
            self.assertEqual(len(doc["projects"]), 1)
            self.assertEqual(len(doc["task_types"]), 1)
            self.assertNotIn("active", doc)
            self.assertNotIn("sync_pending", doc)

        self.assertEqual(
            [e["task_name"] for e in self.store.export_backup("2026-11")["entries"]],
            ["Month edge"],
        )
        self.assertEqual(self.store.export_backup()["month"], "2026-12")
        self.assertEqual(
            [e["task_name"] for e in self.store.export_backup()["entries"]],
            ["December"],
        )

        # An empty current UTC month is still exported so setting changes sync.
        with tempfile.TemporaryDirectory() as tmp:
            empty = Store(tmp, tz=UTC, clock=lambda: self.now[0])
            empty_docs = empty.export_backup_docs()
            self.assertEqual(list(empty_docs), ["2026-12"])
            self.assertEqual(empty_docs["2026-12"]["entries"], [])

    def test_month_grouping_uses_utc_not_local_timezone(self):
        ny = ZoneInfo("America/New_York")
        with tempfile.TemporaryDirectory() as tmp:
            now = stamp(2026, 12, 20, 12)
            store = Store(tmp, tz=ny, clock=lambda: now)
            p = store.add_project("TZ")
            t = store.add_task_type(p["id"], "Test")
            # 2026-12-01 03:00 UTC is 2026-11-30 22:00 in New York.
            store.add_manual_entry(
                "UTC December", p["id"], t["id"],
                stamp(2026, 12, 1, 3), stamp(2026, 12, 1, 4),
            )
            docs = store.export_backup_docs()
            self.assertIn("2026-12", docs)
            self.assertNotIn("2026-11", docs)
            self.assertEqual(docs["2026-12"]["entries"][0]["task_name"], "UTC December")

    def test_dashboard_month_keys_cover_period_in_utc(self):
        self.assertEqual(self.store.dashboard_month_keys("day", 0), ["2026-12"])
        self.assertEqual(self.store.dashboard_month_keys("month", 0), ["2026-12"])
        self.assertEqual(
            self.store.dashboard_month_keys("year", 0),
            [f"2026-{month:02d}" for month in range(1, 13)],
        )

    def test_compute_report_combines_all_device_docs_without_double_counting(self):
        p, t = self.add_project_with_type()
        now = self.now[0]
        local = self.store.add_manual_entry(
            "Local", p["id"], t["id"], now - 3 * 3600, now - 2 * 3600
        )
        remote_doc = {
            "schema": 1,
            "device_id": "other-device",
            "month": "2026-12",
            "projects": [
                dict(p),
                {"id": "rp", "name": "Remote", "created_at": now, "updated_at": now, "deleted": False},
            ],
            "task_types": [
                dict(t),
                {"id": "rt", "project_id": "rp", "name": "Remote Type",
                 "created_at": now, "updated_at": now, "deleted": False},
            ],
            "entries": [
                # Same record id as local must be counted once (tie keeps local).
                dict(local),
                # Another device's tracked time.
                {"id": "re", "project_id": "rp", "task_type_id": "rt",
                 "task_name": "Remote task", "start_ts": now - 2 * 3600,
                 "end_ts": now - 3600, "source": "timer",
                 "created_at": now, "updated_at": now, "deleted": False},
            ],
        }
        report = self.store.compute_report("day", 0, extra_docs=[remote_doc])
        self.assertEqual(report["total_seconds"], 2 * 3600)
        self.assertEqual(
            {row["name"]: row["seconds"] for row in report["by_project"]},
            {"Thesis": 3600, "Remote": 3600},
        )
        self.assertEqual(
            {(row["project_name"], row["task_type_name"]): row["seconds"] for row in report["by_type"]},
            {("Thesis", "Writing"): 3600, ("Remote", "Remote Type"): 3600},
        )
        # Local-only report remains only local data.
        local_report = self.store.compute_report("day", 0)
        self.assertEqual(local_report["total_seconds"], 3600)

if __name__ == "__main__":
    unittest.main()
