import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from db import DB


class DatabaseRetentionTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db = DB(Path(self.temp_dir.name) / "tracker.db")
        self.now = datetime.now()

    def tearDown(self):
        self.db.close()
        self.temp_dir.cleanup()

    def _insert_detail(self, days_ago, keyboard=10, mouse=5):
        ts = (self.now - timedelta(days=days_ago)).isoformat(timespec="seconds")
        conn = self.db._conn
        conn.execute("INSERT INTO keystrokes(ts,count) VALUES(?,?)", (ts, keyboard))
        conn.execute("INSERT INTO mouse_events(ts,count) VALUES(?,?)", (ts, mouse))
        conn.execute(
            "INSERT INTO app_usage(app,title,start,end,path) VALUES(?,?,?,?,?)",
            ("app", "", ts, ts, ""),
        )
        conn.execute(
            "INSERT INTO app_interactions(ts,app,path,keyboard,mouse) VALUES(?,?,?,?,?)",
            (ts, "app", "", keyboard, mouse),
        )
        conn.execute(
            "INSERT INTO interaction_buckets("
            "started_at,ended_at,process_name,executable_path,"
            "keyboard_down_count,mouse_button_count,scroll_event_count,"
            "collector_version,health_state) VALUES(?,?,?,?,?,?,?,?,?)",
            (ts, ts, "app", "", keyboard, mouse, 0, "test", "running"),
        )
        conn.commit()

    def test_build_daily_totals_materializes_raw_counts(self):
        self._insert_detail(days_ago=2)
        self._insert_detail(days_ago=3, keyboard=20, mouse=7)

        count = self.db.build_daily_totals()

        self.assertGreaterEqual(count, 2)
        rows = self.db._conn.execute(
            "SELECT date, keyboard, mouse, responses FROM daily_totals "
            "WHERE date >= ?",
            ((self.now - timedelta(days=5)).strftime("%Y-%m-%d"),),
        ).fetchall()
        by_date = {date: (keyboard, mouse, responses) for date, keyboard, mouse, responses in rows}
        recent = (self.now - timedelta(days=2)).strftime("%Y-%m-%d")
        older = (self.now - timedelta(days=3)).strftime("%Y-%m-%d")
        self.assertEqual(by_date[recent], (10, 5, 15))
        self.assertEqual(by_date[older], (20, 7, 27))

    def test_cleanup_retains_aggregates_longer_than_raw_detail(self):
        self._insert_detail(days_ago=10)
        self._insert_detail(days_ago=220, keyboard=99, mouse=99)

        deleted = self.db.cleanup(days=365, hourly_days=30)

        self.assertGreater(deleted, 0)
        conn = self.db._conn
        recent_ts = (self.now - timedelta(days=10)).isoformat(timespec="seconds")
        old_ts = (self.now - timedelta(days=220)).isoformat(timespec="seconds")
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM keystrokes WHERE ts=?", (recent_ts,)).fetchone()[0],
            1,
        )
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM keystrokes WHERE ts=?", (old_ts,)).fetchone()[0],
            0,
        )
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM interaction_buckets WHERE started_at=?", (old_ts,)).fetchone()[0],
            0,
        )
        # Aggregates follow the longer window, so the old app_usage row survives.
        self.assertEqual(
            conn.execute("SELECT COUNT(*) FROM app_usage WHERE start=?", (old_ts,)).fetchone()[0],
            1,
        )
        # The old raw detail was materialized into daily totals before deletion.
        old_date = (self.now - timedelta(days=220)).strftime("%Y-%m-%d")
        row = conn.execute(
            "SELECT keyboard FROM daily_totals WHERE date=?",
            (old_date,),
        ).fetchone()
        self.assertEqual(row[0], 99)

    def test_daily_list_and_month_heatmap_survive_detail_cleanup(self):
        self._insert_detail(days_ago=220, keyboard=42, mouse=8)
        self.db.cleanup(days=365, hourly_days=30)

        daily = {item["date"]: item["count"] for item in self.db.daily_keystrokes(365)}
        old_date = (self.now - timedelta(days=220)).strftime("%Y-%m-%d")
        self.assertEqual(daily.get(old_date), 42)

        month = self.db.month_heatmap(
            (self.now - timedelta(days=220)).strftime("%Y-%m")
        )
        day = next(item for item in month["days"] if item["date"] == old_date)
        self.assertEqual(day["keyboard"], 42)
        self.assertEqual(day["responses"], 50)

    def test_compact_and_file_size_report(self):
        self._insert_detail(days_ago=1)

        self.assertGreater(self.db.file_size(), 0)
        self.db.compact()
        self.assertGreater(self.db.file_size(), 0)

    def test_midnight_cutoff_and_daily_totals_never_overwrite_downward(self):
        old_day = (self.now.date() - timedelta(days=30)).isoformat()
        # 模拟当天早晚两段输入：先落库完整全天合计 120，随后假设部分原始明细被裁掉只剩 30。
        self.db._conn.execute(
            "INSERT INTO daily_totals(date,keyboard,mouse,responses,updated_at) VALUES(?,?,?,?,?)",
            (old_day, 100, 20, 120, f"{old_day}T23:59:59"),
        )
        self.db._conn.execute(
            "INSERT INTO keystrokes(ts,count) VALUES(?,?)",
            (f"{old_day}T20:00:00", 30),
        )
        self.db._conn.execute(
            "INSERT INTO mouse_events(ts,count) VALUES(?,?)",
            (f"{old_day}T20:00:00", 5),
        )
        self.db._conn.commit()

        self.db.build_daily_totals()
        row = self.db._conn.execute(
            "SELECT keyboard, mouse, responses FROM daily_totals WHERE date=?",
            (old_day,),
        ).fetchone()
        self.assertEqual(row, (100, 20, 120))

        # 保留截止点必须对齐 00:00:00，不能截断半天。
        cutoff = self.db._midnight_cutoff(180)
        self.assertTrue(cutoff.endswith("T00:00:00"))

    def test_optimize_storage_rolls_up_losslessly_and_coalesces_heartbeats(self):
        from interaction_rhythm.observations import InteractionBucket

        old_base = datetime(2026, 10, 10, 14, 20, 0).astimezone()
        # 同分钟内写入 4 个 1 秒桶，带重复长路径
        for sec in range(4):
            self.db.add_interaction_bucket(
                InteractionBucket(
                    started_at=old_base + timedelta(seconds=sec),
                    ended_at=old_base + timedelta(seconds=sec + 1),
                    app="Code.exe",
                    path=r"C:\Program Files\VSCode\Code.exe",
                    keyboard_down_count=5,
                    mouse_button_count=2,
                    scroll_event_count=1,
                    health_state="running",
                )
            )
        # 手工插入碎片化 30 秒段和重复稳态心跳（模拟旧版遗留库）
        for i in range(4):
            s = (old_base + timedelta(seconds=30 * i)).isoformat(timespec="seconds")
            e = (old_base + timedelta(seconds=30 * (i + 1))).isoformat(timespec="seconds")
            self.db._conn.execute(
                "INSERT INTO observation_segments(component,state,started_at,ended_at,detail,collector_version) "
                "VALUES('collector','running',?,?,'','0.10.1.1')",
                (s, e),
            )
            self.db._conn.execute(
                "INSERT INTO collector_states(component,state,observed_at,detail,collector_version) "
                "VALUES('system','running',?,'heartbeat','0.10.1.1')",
                (e,),
            )
        self.db._conn.commit()

        summary = self.db.optimize_storage(rollup_days=2)
        self.assertEqual(summary["buckets_removed"], 3)
        self.assertGreaterEqual(summary["segments_merged"], 3)
        self.assertGreaterEqual(summary["states_pruned"], 3)

        # 汇总指标必须 100% 不漂移
        metrics = self.db.day_metrics("2026-10-10")
        self.assertEqual(metrics["events"]["keyboard_down_count"], 20)
        self.assertEqual(metrics["events"]["mouse_button_count"], 8)
        self.assertEqual(metrics["events"]["scroll_event_count"], 4)
        self.assertEqual(metrics["coverage"]["healthy_seconds"], 120)
        # app_paths 完整保留路径
        path_row = self.db._conn.execute(
            "SELECT path FROM app_paths WHERE app='Code.exe'"
        ).fetchone()
        self.assertEqual(path_row[0], r"C:\Program Files\VSCode\Code.exe")

        # 二次运行完全幂等
        summary2 = self.db.optimize_storage(rollup_days=2)
        self.assertEqual(summary2, {
            "paths_stripped": 0,
            "buckets_removed": 0,
            "legacy_rows_removed": 0,
            "segments_merged": 0,
            "states_pruned": 0,
        })

    def test_live_observation_segments_and_heartbeats_update_in_place(self):
        base = datetime(2026, 11, 28, 10, 0, 0).astimezone()
        self.db.add_observation_segment("collector", "running", base, base + timedelta(seconds=30))
        self.db.add_observation_segment("collector", "running", base + timedelta(seconds=30), base + timedelta(seconds=60))
        self.db.add_observation_segment("collector", "locked", base + timedelta(seconds=60), base + timedelta(seconds=90))
        segs = self.db._conn.execute(
            "SELECT state, started_at, ended_at FROM observation_segments ORDER BY id"
        ).fetchall()
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[0][0], "running")
        self.assertEqual(segs[0][2], (base + timedelta(seconds=60)).isoformat(timespec="seconds"))
        self.assertEqual(segs[1][0], "locked")

        self.db.record_collector_state("system", "running", base, "heartbeat")
        self.db.record_collector_state("system", "running", base + timedelta(seconds=30), "heartbeat")
        self.db.record_collector_state("system", "locked", base + timedelta(seconds=60), "")
        states = self.db._conn.execute(
            "SELECT state, observed_at FROM collector_states WHERE component='system' ORDER BY id"
        ).fetchall()
        self.assertEqual(len(states), 2)
        self.assertEqual(states[0][1], (base + timedelta(seconds=30)).isoformat(timespec="seconds"))
        self.assertEqual(states[1][0], "locked")


if __name__ == "__main__":
    unittest.main()
