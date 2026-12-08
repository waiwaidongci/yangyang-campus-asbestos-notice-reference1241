"""Lifecycle fix tests: expiry/withdrawal answers, frozen copies, cleanup idempotency
and the 32-lane / 200-notice read-back latency contract."""
import json
import statistics
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from service.application import Application
from service.domain import cleanup as cleanup_module
from service.domain import workflow
from service.errors import ServiceError


class LifecycleCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "lifecycle.sqlite3"
        self.app = Application(self.db, workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        self.shelf = "campus-desk"
        self.actor = "desk-clerk"
        self.call("open-evidence-shelf", {"shelf": self.shelf, "clock": 10})
        self.call("register-audience", {
            "shelf": self.shelf, "actor": self.actor, "expected_epoch": 0, "expires": 9000,
            "role": "editor", "channels": ["public-notice", "campus-desk"],
            "scopes": ["published"], "sponsor": "none"})

    def call(self, action, data):
        return self.app.dispatch(action, data)[0]

    def expect_error(self, action, data, status, code):
        with self.assertRaises(ServiceError) as caught:
            self.call(action, data)
        self.assertEqual((caught.exception.status, caught.exception.code), (status, code))

    def notice_row(self, document, number, zone, window, *, building="north-learning",
                   aliases=("北园 学习楼", "北园 教学楼"), zones=("连廊 206",),
                   kind="announcement", quotation=None, heading=None, scope="published",
                   starts=10, until=5000):
        return {
            "operation": "upsert", "scope": scope, "starts": starts, "until": until,
            "document": document,
            "record": {
                "heading": heading or f"北园告示第 {number} 号",
                "quotation": quotation or f"{document} 原版原文第 {number} 号，窗口 {window[0]} 至 {window[1]}。",
                "campus": "songlan", "building": building, "aliases": list(aliases),
                "zone_id": zone, "zones": list(zones), "window": list(window),
                "kind": kind, "notice_number": number},
        }

    def publish(self, edition, rows, generation=0):
        staged = self.call("stage-campus-public-notices", {
            "shelf": self.shelf, "edition": edition, "expected_generation": generation, "rows": rows})
        self.assertEqual(staged["accepted"], len(rows), staged)
        return self.call("publish-campus-notice-edition", {
            "shelf": self.shelf, "edition": edition, "expected_generation": generation})["generation"]

    def locate(self, hour, zone_hint="连廊 206", building_hint="北园 学习楼",
               words="北园 连廊 公告"):
        return self.call("locate-closure-notice", {
            "shelf": self.shelf, "actor": self.actor, "channel": "public-notice",
            "query": {"words": words, "campus": "songlan", "building_hint": building_hint,
                      "zone_hint": zone_hint, "visit_hour": hour}})

    def counts(self):
        with self.app.storage.connection() as db:
            return (db.execute("SELECT COUNT(*) FROM notice_cleanup_jobs").fetchone()[0],
                    db.execute("SELECT COUNT(*) FROM notice_dispositions").fetchone()[0],
                    db.execute("SELECT COUNT(*) FROM evidence_copy_snapshots").fetchone()[0])

    def seed_five_expired(self):
        rows = [self.notice_row(f"doc-{i}", 100 + i, f"zone-{i}", [0, 100 + i],
                                building=f"building-{i}", aliases=(f"楼 {i}",),
                                zones=(f"房间 {i}",)) for i in range(5)]
        self.publish("edition-5", rows)
        return rows


class ExpiryAnswerTests(LifecycleCase):
    def test_expired_endpoint_reports_last_valid_moment_without_original_text(self):
        self.publish("morning", [self.notice_row("bulletin-1", 28, "north-hall-206", [650, 702])])
        boundary = self.locate(701)
        self.assertEqual(boundary["decision"]["state"], "closure_notice_found")
        self.assertEqual(boundary["decision"]["notice"], 28)
        self.assertEqual(len(boundary["citations"]), 1)

        answer = self.locate(702)  # the end endpoint is outside the half-open window
        decision = answer["decision"]
        self.assertEqual(decision["state"], "notice_expired")
        self.assertFalse(decision["issuable"])
        self.assertEqual(decision["reason"], "window_expired")
        self.assertEqual(decision["window"], [650, 702])
        self.assertEqual(decision["last_valid_at"], 702)
        self.assertEqual(decision["last_valid_hour"], 701)
        self.assertEqual(decision["notice"], 28)
        self.assertEqual(answer["citations"], [])
        self.assertNotIn("原版原文第 28 号", json.dumps(answer, ensure_ascii=False))

    def test_expired_newest_notice_is_not_replaced_by_old_notice(self):
        self.publish("morning", [
            self.notice_row("old-bulletin", 28, "north-hall-206", [650, 702],
                            quotation="OLD-ORIGINAL-28"),
            self.notice_row("bulletin-2", 32, "north-hall-203", [650, 702],
                            zones=("连廊 203",)),
        ])
        generation = self.publish("afternoon", [
            self.notice_row("correction-slip", 31, "north-hall-206", [686, 744],
                            kind="schedule-correction", aliases=("求知楼", "北园 学习楼"),
                            zones=("东侧连桥 206", "连廊 206"), quotation="NEW-ORIGINAL-31")], generation=1)
        self.assertEqual(generation, 2)

        expired = self.locate(760)
        self.assertEqual(expired["decision"]["state"], "notice_expired")
        self.assertEqual(expired["decision"]["notice"], 31)
        self.assertEqual(expired["decision"]["window"], [686, 744])
        self.assertEqual(expired["decision"]["last_valid_at"], 744)
        self.assertEqual(expired["citations"], [])
        rendered = json.dumps(expired, ensure_ascii=False)
        self.assertNotIn("NEW-ORIGINAL-31", rendered)
        self.assertNotIn("OLD-ORIGINAL-28", rendered)

        # Before the newest window starts the established contract still names
        # the highest notice number (not the in-window older one).
        before = self.locate(670)
        self.assertEqual(before["decision"]["state"], "outside_posted_window")
        self.assertTrue(before["decision"]["issuable"])
        self.assertEqual(before["decision"]["notice"], 31)
        self.assertEqual(before["citations"][0]["document"], "correction-slip")

        found = self.locate(720)
        self.assertEqual(found["decision"]["state"], "closure_notice_found")
        self.assertEqual(found["citations"][0]["quotation"], "NEW-ORIGINAL-31")


class WithdrawalAnswerTests(LifecycleCase):
    def _withdraw_latest(self, *, keep_old=True):
        rows = []
        if keep_old:
            rows.append(self.notice_row("old-bulletin", 28, "north-hall-206", [650, 702],
                                        quotation="OLD-ORIGINAL-28"))
        rows.append(self.notice_row("correction-slip", 31, "north-hall-206", [686, 744],
                                    kind="schedule-correction",
                                    aliases=("求知楼", "北园 学习楼"),
                                    zones=("东侧连桥 206", "连廊 206"),
                                    quotation="WITHDRAWN-ORIGINAL-31"))
        self.publish("morning", rows)
        self.publish("afternoon", [
            self.notice_row("correction-slip", 31, "north-hall-206", [686, 744],
                            kind="schedule-correction",
                            aliases=("求知楼", "北园 学习楼"),
                            zones=("东侧连桥 206", "连廊 206"),
                            quotation="WITHDRAWN-ORIGINAL-31")], generation=1)
        self.publish("evening", [{"operation": "remove", "document": "correction-slip"}], generation=2)

    def test_withdrawn_latest_blocks_old_notice_from_becoming_current(self):
        self._withdraw_latest()
        # At 670 the old #28 window is open; the latest #31 is withdrawn.
        answer = self.locate(670)
        decision = answer["decision"]
        self.assertEqual(decision["state"], "notice_withdrawn")
        self.assertFalse(decision["issuable"])
        self.assertEqual(decision["reason"], "source_withdrawn")
        self.assertEqual(decision["notice"], 31)
        self.assertEqual(decision["window"], [686, 744])
        self.assertEqual(decision["last_valid_at"], 744)
        self.assertEqual(decision["document"], "correction-slip")
        self.assertEqual(decision["withdrawn_edition"], "evening")
        self.assertEqual(answer["citations"], [])
        rendered = json.dumps(answer, ensure_ascii=False)
        self.assertNotIn("WITHDRAWN-ORIGINAL-31", rendered)
        self.assertNotIn("OLD-ORIGINAL-28", rendered)

        again = self.locate(720)
        self.assertEqual(again["decision"]["state"], "notice_withdrawn")
        self.assertEqual(again["decision"]["reason"], "source_withdrawn")

        original = self.call("inspect-notice-original", {
            "shelf": self.shelf, "actor": self.actor, "channel": "public-notice",
            "notice": 31, "visit_hour": 720})
        self.assertEqual(original["quotation"], "WITHDRAWN-ORIGINAL-31")
        self.assertEqual(original["status"], "withdrawn")
        self.assertFalse(original["current_basis"])

    def test_withdrawn_lineage_without_any_active_row_still_reports_reason(self):
        self._withdraw_latest(keep_old=False)
        answer = self.locate(720)
        self.assertEqual(answer["decision"]["state"], "notice_withdrawn")
        self.assertEqual(answer["decision"]["notice"], 31)
        self.assertEqual(answer["citations"], [])

    def test_private_scope_still_suppresses_whole_zone(self):
        self.publish("morning", [self.notice_row("bulletin-1", 28, "north-hall-206", [650, 702])])
        self.publish("private-edition", [
            self.notice_row("private-doc", 28, "north-hall-206", [650, 702],
                            quotation="RESTRICTED-TEXT", scope="restricted")], generation=1)
        answer = self.locate(670)
        self.assertEqual(answer["decision"], {"state": "evidence_unavailable", "issuable": False})
        self.assertEqual(answer["citations"], [])
        self.assertNotIn("RESTRICTED-TEXT", json.dumps(answer, ensure_ascii=False))


class FrozenCopyTests(LifecycleCase):
    def test_issued_copy_keeps_original_text_through_withdrawal_and_cleanup(self):
        self.publish("morning", [
            self.notice_row("live-notice", 909, "north-hall-909", [600, 800],
                           zones=("连廊 909",), quotation="FROZEN-ORIGINAL-QUOTE-2026")])
        query = {"words": "连廊 909", "campus": "songlan", "building_hint": "北园 学习楼",
                 "zone_hint": "连廊 909", "visit_hour": 700}
        opened = self.call("open-campus-notice-file", {
            "shelf": self.shelf, "actor": self.actor, "channel": "public-notice",
            "query": query, "file": "file-909"})
        self.assertEqual(opened["decision"]["state"], "closure_notice_found")
        self.call("prepare-evidence-copy", {"file": "file-909", "actor": self.actor,
                                             "turn": 1, "copy": "copy-909"})
        issued = self.call("issue-evidence-copy", {"file": "file-909", "actor": self.actor,
                                                   "copy": "copy-909"})
        receipt = issued["receipt"]
        quote = issued["citations"][0]["quotation"]
        self.assertEqual(quote, "FROZEN-ORIGINAL-QUOTE-2026")

        # The latest notice is撤下 and the cleanup sweep records the disposition.
        self.publish("evening", [{"operation": "remove", "document": "live-notice"}], generation=1)
        first = self.call("cleanup-campus-public-notices", {
            "shelf": self.shelf, "cleanup_id": "cleanup-909", "at_hour": 900})
        retry = self.call("cleanup-campus-public-notices", {
            "shelf": self.shelf, "cleanup_id": "cleanup-909", "at_hour": 900})
        self.assertEqual(first["receipt"], retry["receipt"])
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["dispositions"][0]["status"], "withdrawn")

        frozen = self.call("read-evidence-copy", {
            "file": "file-909", "actor": self.actor, "copy": "copy-909"})
        self.assertTrue(frozen["original_retained"])
        self.assertEqual(frozen["status"], "issued")
        self.assertEqual(frozen["receipt"], receipt)
        self.assertEqual(frozen["citations"][0]["quotation"], quote)
        self.assertEqual(frozen["decision"]["state"], "closure_notice_found")

        live = self.locate(700, zone_hint="连廊 909")
        self.assertEqual(live["decision"]["state"], "notice_withdrawn")
        self.assertEqual(live["citations"], [])
        # Cleanup never touched the copy snapshot ledger.
        jobs, dispositions, snapshots = self.counts()
        self.assertEqual(snapshots, 1)
        self.assertEqual(dispositions, 1)


class CleanupIdempotencyTests(LifecycleCase):
    def test_batch_retry_adds_no_disposition_and_keeps_receipt(self):
        self.seed_five_expired()
        payload = {"shelf": self.shelf, "cleanup_id": "batch-1", "at_hour": 5000}
        first = self.call("cleanup-campus-public-notices", payload)
        self.assertEqual(first["total"], 5)
        self.assertEqual(first["counts"]["expired"], 5)
        receipt = first["receipt"]
        jobs, dispositions, _ = self.counts()
        self.assertEqual((jobs, dispositions), (1, 5))

        second = self.call("cleanup-campus-public-notices", payload)
        self.assertTrue(second["replayed"])
        self.assertEqual(second["receipt"], receipt)
        self.assertEqual(second["dispositions"], first["dispositions"])
        jobs2, dispositions2, _ = self.counts()
        self.assertEqual((jobs2, dispositions2), (1, 5))

        self.expect_error("cleanup-campus-public-notices",
                          {**payload, "at_hour": 10}, 409, "cleanup_conflict")

        read = self.call("read-cleanup-result", {"shelf": self.shelf, "cleanup_id": "batch-1"})
        self.assertEqual(read["receipt"], receipt)
        listing = self.call("list-notice-dispositions", {"shelf": self.shelf, "status": "expired"})
        self.assertEqual(listing["total"], 5)

    def test_concurrent_same_job_has_single_disposition_order(self):
        rows = [self.notice_row(f"race-{i}", 200 + i, f"race-zone-{i}", [0, 50],
                                building="race-bldg", aliases=("竞楼",), zones=(f"竞房 {i}",))
                for i in range(10)]
        self.publish("race-edition", rows)
        payload = {"shelf": self.shelf, "cleanup_id": "shared-race", "at_hour": 5000,
                   "documents": [row["document"] for row in rows]}
        with ThreadPoolExecutor(max_workers=32) as pool:
            outcomes = list(pool.map(lambda _: self.call("cleanup-campus-public-notices", payload),
                                     range(32)))
        self.assertEqual(len({item["receipt"] for item in outcomes}), 1)
        self.assertTrue(any(item["replayed"] for item in outcomes))
        jobs, dispositions, _ = self.counts()
        self.assertEqual(jobs, 1)
        self.assertEqual(dispositions, 10)

    def test_domain_module_entry_point_and_alias_action(self):
        self.seed_five_expired()
        with self.app.storage.connection() as db:
            with self.app.storage.transaction(db):
                result = cleanup_module.cleanup_notices(
                    db, {"shelf": self.shelf, "cleanup_id": "direct-job", "at_hour": 5000})
        self.assertEqual(result["total"], 5)
        aliased = self.call("cleanup-expired-notices",
                            {"shelf": self.shelf, "cleanup_id": "alias-job", "at_hour": 5000})
        self.assertEqual(aliased["total"], 5)
        item = self.call("read-notice-disposition", {"shelf": self.shelf, "notice": 100})
        self.assertEqual(item["status"], "expired")


class CleanupPerformanceTests(unittest.TestCase):
    def test_32_lanes_clean_200_notices_and_readback_p95_under_1500ms(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "perf.sqlite3", workflow.configure,
                          workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        shelf = "perf-shelf"
        app.dispatch("open-evidence-shelf", {"shelf": shelf, "clock": 10})[0]
        app.dispatch("register-audience", {
            "shelf": shelf, "actor": "perf", "expected_epoch": 0, "expires": 9000,
            "role": "editor", "channels": ["public-notice"], "scopes": ["published"],
            "sponsor": "none"})[0]

        def row(i):
            return {"operation": "upsert", "scope": "published", "starts": 10, "until": 5000,
                    "document": f"perf-n{i:03d}",
                    "record": {"heading": f"性能告示 {i}", "quotation": f"perf-original-{i}",
                               "campus": "songlan", "building": f"perf-bldg-{i % 16}",
                               "aliases": [f"性能楼 {i % 16}"], "zone_id": f"perf-zone-{i:03d}",
                               "zones": [f"性能房间 {i:03d}"], "window": [0, 100 + i % 50],
                               "kind": "announcement", "notice_number": 5000 + i}}

        generation = 0
        for chunk_index, start in enumerate(range(0, 200, 90)):
            chunk = [row(i) for i in range(start, min(start + 90, 200))]
            staged = app.dispatch("stage-campus-public-notices", {
                "shelf": shelf, "edition": f"perf-ed-{chunk_index}",
                "expected_generation": generation, "rows": chunk})[0]
            self.assertEqual(staged["accepted"], len(chunk))
            generation = app.dispatch("publish-campus-notice-edition", {
                "shelf": shelf, "edition": f"perf-ed-{chunk_index}",
                "expected_generation": generation})[0]["generation"]

        def clean(i):
            return app.dispatch("cleanup-campus-notice",
                                {"shelf": shelf, "document": f"perf-n{i:03d}", "at_hour": 5000})[0]

        started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=32) as pool:
            cleaned = list(pool.map(clean, range(200)))
        cleanup_wall = (time.perf_counter() - started) * 1000
        self.assertTrue(all(item["status"] == "expired" for item in cleaned))

        # Retrying the same per-notice cleanup at scale must not add rows/jobs.
        with ThreadPoolExecutor(max_workers=32) as pool:
            list(pool.map(clean, range(200)))
        with app.storage.connection() as db:
            disposition_rows = db.execute(
                "SELECT COUNT(*) FROM notice_dispositions WHERE shelf=?", (shelf,)).fetchone()[0]
            job_rows = db.execute(
                "SELECT COUNT(*) FROM notice_cleanup_jobs WHERE shelf=?", (shelf,)).fetchone()[0]
        self.assertEqual(disposition_rows, 200)
        self.assertEqual(job_rows, 200)

        read_times = []
        for i in range(200):
            t0 = time.perf_counter()
            readback = app.dispatch("read-notice-disposition",
                                    {"shelf": shelf, "document": f"perf-n{i:03d}"})[0]
            read_times.append((time.perf_counter() - t0) * 1000)
            self.assertEqual(readback["document"], f"perf-n{i:03d}")
        ordered = sorted(read_times)
        p95 = ordered[int(0.95 * len(ordered)) - 1]
        p50 = statistics.median(read_times)
        print(f"\n[perf] cleanup 200/32 lanes wall={cleanup_wall:.0f}ms; "
              f"readback p50={p50:.2f}ms p95={p95:.2f}ms max={ordered[-1]:.2f}ms")
        self.assertLessEqual(p95, 1500, f"read-back p95 {p95:.1f}ms exceeds 1500ms")


class FacadeAliasTests(LifecycleCase):
    def test_compatibility_modules_and_action_aliases_resolve(self):
        from service.domain import dispositions, notice_cleanup, notice_lifecycle
        from service.domain import workflow

        for name in ("cleanup-campus-public-notices", "cleanup-expired-notices",
                     "cleanup-campus-notices", "cleanup", "cleanup-campus-notice",
                     "read-notice-disposition", "list-notice-dispositions",
                     "inspect-notice-original", "read-evidence-copy"):
            self.assertIn(name, workflow.ACTIONS, name)
        self.assertIs(notice_cleanup.run_cleanup, cleanup_module.run_cleanup)
        self.assertIs(notice_lifecycle.run_cleanup, cleanup_module.run_cleanup)
        self.assertIs(dispositions.run_cleanup, cleanup_module.run_cleanup)
        self.assertEqual(notice_lifecycle.STATUS_EXPIRED, "expired")

        self.seed_five_expired()
        with self.app.storage.connection() as db:
            with self.app.storage.transaction(db):
                result = notice_lifecycle.reconcile_notice_lifecycle(
                    db, {"shelf": self.shelf, "cleanup_id": "facade-job", "at_hour": 5000})
        self.assertEqual(result["total"], 5)
        listed = self.call("list-cleanup-notices", {"shelf": self.shelf})
        self.assertEqual(listed["total"], 5)


if __name__ == "__main__":
    unittest.main()
