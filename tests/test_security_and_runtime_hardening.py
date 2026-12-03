"""安全边界、热备份/热恢复、并发去重、HTTP/1.1 与进程拆分回归测试。"""
from __future__ import annotations

import http.client
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import settings
from db import DB
from interaction_rhythm.data_backup import DataBackupError, DataBackupManager
from interaction_rhythm.service import AgentDeepReadJobManager, ReplayJobManager
from stats import StatsServer


def _http_request(port: int, method: str, path: str, body: dict | None = None, headers: dict | None = None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        hdrs = {"Host": f"127.0.0.1:{port}"}
        if headers:
            hdrs.update(headers)
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
            hdrs["Content-Length"] = str(len(payload))
        conn.request(method, path, body=payload, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, dict(resp.getheaders()), raw
    finally:
        conn.close()


class SecurityAndRuntimeHardeningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ir-hardening-")
        self.data_dir = Path(self.tmp.name) / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db = DB(self.data_dir / "tracker.db")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_get_settings_requires_session_cookie_and_redacts_api_key(self):
        with patch.object(settings, "_settings_path", return_value=self.data_dir / "settings.json"), patch.object(
            settings, "_read_run_value", return_value=""
        ), patch.object(settings, "_write_run_value"), patch.object(settings, "_delete_run_value"):
            settings.save_settings({"ai_api_key": "sk-top-secret-12345"})
            server = StatsServer(self.db, port=0)
            server.start()
            try:
                status, _hdrs, _raw = _http_request(server.port, "GET", "/api/settings")
                self.assertEqual(status, 403)

                cookie = f"{server.guard.COOKIE_NAME}={server.guard.token}"
                status2, _hdrs2, raw2 = _http_request(
                    server.port,
                    "GET",
                    "/api/settings",
                    headers={"Cookie": cookie, "Origin": f"http://127.0.0.1:{server.port}"},
                )
                self.assertEqual(status2, 200)
                data = json.loads(raw2.decode("utf-8"))
                self.assertTrue(data["ok"])
                self.assertEqual(data["settings"]["ai_api_key"], "")
                self.assertTrue(data["settings"]["ai_api_key_configured"])
                self.assertNotIn("sk-top-secret-12345", raw2.decode("utf-8"))
            finally:
                server.stop()

    def test_http11_keep_alive_and_multi_server_isolation(self):
        opened = []
        server1 = StatsServer(self.db, port=0, shutdown_token="tok-1", open_ui_callback=lambda: opened.append("s1"))
        tmp2 = tempfile.TemporaryDirectory(prefix="ir-hardening-2-")
        db2 = DB(Path(tmp2.name) / "tracker.db")
        server2 = StatsServer(db2, port=0, shutdown_token="tok-2", open_ui_callback=lambda: opened.append("s2"))
        server1.start()
        server2.start()
        try:
            # Keep-Alive 复用单条 TCP 连接连续发 2 个请求
            conn = http.client.HTTPConnection("127.0.0.1", server1.port, timeout=5)
            try:
                conn.request("GET", "/api/internal/status", headers={"Host": f"127.0.0.1:{server1.port}"})
                r1 = conn.getresponse()
                r1.read()
                self.assertEqual(r1.status, 200)
                self.assertEqual(r1.version, 11)

                conn.request("GET", "/api/today", headers={"Host": f"127.0.0.1:{server1.port}"})
                r2 = conn.getresponse()
                r2.read()
                self.assertEqual(r2.status, 200)
            finally:
                conn.close()

            # 实例隔离：tok-1 仅对 server1 生效，不能唤醒 server2
            st_wrong, _, _ = _http_request(server2.port, "POST", "/api/internal/open-ui", body={"token": "tok-1"})
            self.assertEqual(st_wrong, 403)
            st_ok, _, _ = _http_request(server1.port, "POST", "/api/internal/open-ui", body={"token": "tok-1"})
            self.assertEqual(st_ok, 200)
            time.sleep(0.1)
            self.assertEqual(opened, ["s1"])
        finally:
            server1.stop()
            server2.stop()
            db2.close()
            tmp2.cleanup()

    def test_backup_rejects_path_traversal_and_handles_live_sqlite_hot_backup_restore(self):
        self.db.add_keystrokes(42, "Code.exe")
        manager = DataBackupManager(
            data_dir=self.data_dir,
            app_version="0.2.0",
            pause_callback=self.db.checkpoint,
            restore_pause_callback=self.db.suspend_for_restore,
            restore_resume_callback=self.db.resume_after_restore,
        )
        for bad_id in ("../escape", "..\\escape", "a/b", "a\\b", ".", "..", ""):
            with self.assertRaises(DataBackupError):
                manager.delete_backup(bad_id)
            with self.assertRaises(DataBackupError):
                manager.restore_backup(bad_id)

        info = manager.create_backup(name="live-snap", source="manual")
        # 在线备份生成的 tracker.db 应为独立自洽 SQLite 文件，不含脏 WAL 边文件
        self.assertTrue((info.path / "tracker.db").exists())
        self.assertFalse((info.path / "tracker.db-wal").exists())
        conn = sqlite3.connect(str(info.path / "tracker.db"))
        try:
            self.assertEqual(conn.execute("SELECT SUM(count) FROM keystrokes").fetchone()[0], 42)
        finally:
            conn.close()

        # 修改活库后执行热恢复，不抛 WinError 32 且恢复至 42
        self.db.add_keystrokes(100, "Code.exe")
        self.assertEqual(self.db.today_stats()["keystrokes"], 142)
        manager.restore_backup(info.id)
        self.assertEqual(self.db.today_stats()["keystrokes"], 42)

    def test_async_job_managers_deduplicate_inflight_requests(self):
        gate = threading.Event()
        calls = []

        def slow_replay(date):
            calls.append(date)
            gate.wait(timeout=2)
            return {"ok": True, "date": date}

        mgr = ReplayJobManager(slow_replay)
        j1 = mgr.submit("2026-11-28")
        j2 = mgr.submit("2026-11-28")
        self.assertEqual(j1["job_id"], j2["job_id"])
        gate.set()
        mgr.wait(j1["job_id"], timeout=2)
        self.assertEqual(len(calls), 1)

        gate2 = threading.Event()
        calls2 = []

        def slow_deep(payload):
            calls2.append(payload)
            gate2.wait(timeout=2)
            return {"ok": True}

        amgr = AgentDeepReadJobManager(slow_deep)
        a1 = amgr.submit("2026-11-28", "understand_personal_rhythm", False, "week")
        a2 = amgr.submit("2026-11-28", "understand_personal_rhythm", False, "week")
        self.assertEqual(a1["job_id"], a2["job_id"])
        gate2.set()
        amgr.wait(a1["job_id"], timeout=2)
        self.assertEqual(len(calls2), 1)

    def test_corrupt_settings_json_is_quarantined_not_silently_lost(self):
        bad_path = self.data_dir / "settings.json"
        bad_path.write_text("{corrupt json", encoding="utf-8")
        with patch.object(settings, "_settings_path", return_value=bad_path), patch.object(
            settings, "_read_run_value", return_value=""
        ):
            loaded = settings.get_settings()
        self.assertEqual(loaded["theme"], "light")
        quarantined = list(self.data_dir.glob("settings.json.corrupt.*"))
        self.assertEqual(len(quarantined), 1)


if __name__ == "__main__":
    unittest.main()
