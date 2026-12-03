"""原生 stdio MCP Server、只读数据库模式、唯一真源报告提示词与 /api/mcp/config 测试。"""
from __future__ import annotations

import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from db import DB
from interaction_rhythm.mcp_server import (
    MCP_SERVER_NAME,
    MCPServer,
    build_mcp_client_config,
    run_mcp_server,
)
from interaction_rhythm.observations import InteractionBucket
from stats import StatsServer


def _seed_mcp_db(data_dir: Path, target_date: str = "2026-08-15") -> Path:
    db_path = data_dir / "tracker.db"
    db = DB(db_path)
    tz8 = timezone(timedelta(hours=8))
    base = datetime.strptime(target_date, "%Y-%m-%d")
    try:
        for offset in range(10, -1, -1):
            d = base - timedelta(days=offset)
            t0 = datetime(d.year, d.month, d.day, 9, 0, 0, tzinfo=tz8)
            for i in range(6):
                a_end = t0 + timedelta(seconds=240)
                b_end = a_end + timedelta(seconds=30)
                db.add_session("Antigravity.exe", "secret title", t0.isoformat(), a_end.isoformat(), r"C:\Apps\Antigravity.exe")
                db.add_session("chrome.exe", "private page", a_end.isoformat(), b_end.isoformat(), r"C:\Apps\chrome.exe")
                t0 = b_end
            for m in range(40):
                ts = datetime(d.year, d.month, d.day, 9, m, 0, tzinfo=tz8)
                db.add_interaction_bucket(InteractionBucket(
                    started_at=ts,
                    ended_at=ts + timedelta(seconds=1),
                    app="Antigravity.exe",
                    path=r"C:\Apps\Antigravity.exe",
                    keyboard_down_count=90 if offset == 0 else 45,
                    mouse_button_count=6,
                    scroll_event_count=2,
                ))
            db.add_observation_segment(
                "collector", "running",
                datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=tz8),
                datetime(d.year, d.month, d.day, 23, 59, 0, tzinfo=tz8),
            )
    finally:
        db.close()
    return db_path


class NativeMCPServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ir-mcp-test-")
        self.data_dir = Path(self.tmp.name)
        self.db_path = _seed_mcp_db(self.data_dir, "2026-08-15")

    def tearDown(self):
        self.tmp.cleanup()

    def test_readonly_db_blocks_writes(self):
        ro_db = DB(self.db_path, read_only=True)
        try:
            self.assertEqual(ro_db.date_range()[1], "2026-08-15")
            with self.assertRaises(sqlite3.OperationalError):
                ro_db._conn.execute("INSERT INTO keystrokes(ts, count) VALUES('2026-08-15T10:00:00', 1)")
        finally:
            ro_db.close()

    def test_protocol_tools_prompts_resources_and_privacy_masking(self):
        (self.data_dir / "settings.json").write_text(
            json.dumps({"hidden_apps": ["chrome.exe"], "ai_api_key_protected": "dpapi-secret"}),
            encoding="utf-8",
        )
        server = MCPServer(db_path=self.db_path, data_dir=self.data_dir)

        init = server.handle_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26"},
        })
        self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(init["result"]["serverInfo"]["name"], MCP_SERVER_NAME)
        self.assertIsNone(server.handle_request({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "ping"})["result"], {})

        tools_resp = server.handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}})
        tool_names = [item["name"] for item in tools_resp["result"]["tools"]]
        self.assertEqual(len(tool_names), 7)
        for item in tools_resp["result"]["tools"]:
            self.assertTrue(item["annotations"]["readOnlyHint"])

        # 逐个调用 7 个只读工具并校验隐私脱敏与字段清洁
        tool_cases = [
            ("get_overview", {}),
            ("get_day_rhythm", {"date": "2026-08-15"}),
            ("get_period_report_data", {"period": "weekly", "end_date": "2026-08-15"}),
            ("get_period_report_data", {"period": "monthly", "end_date": "2026-08"}),
            ("get_wave_detail", {"date": "2026-08-15", "start_hhmm": "09:00", "end_hhmm": "10:00"}),
            ("get_app_history", {"app_name": "Antigravity", "end_date": "2026-08-15", "days": 14}),
            ("get_period_comparison", {"end_date": "2026-08-15", "days": 28}),
            ("get_day_switches", {"date": "2026-08-15", "top_n": 5}),
        ]
        for idx, (name, args) in enumerate(tool_cases, start=10):
            resp = server.handle_request({
                "jsonrpc": "2.0",
                "id": idx,
                "method": "tools/call",
                "params": {"name": name, "arguments": args},
            })
            self.assertFalse(resp["result"]["isError"], name)
            raw_text = resp["result"]["content"][0]["text"]
            self.assertNotIn("secret title", raw_text)
            self.assertNotIn("private page", raw_text)
            self.assertNotIn("dpapi-secret", raw_text)
            self.assertNotIn(r"C:\Apps", raw_text)
            # chrome.exe 已配置为隐藏应用，不得明文泄露
            self.assertNotIn("chrome", raw_text.lower(), name)

        # Prompts & Resources
        prompts_list = server.handle_request({"jsonrpc": "2.0", "id": 30, "method": "prompts/list", "params": {}})
        self.assertEqual([p["name"] for p in prompts_list["result"]["prompts"]], ["write_rhythm_report", "daily_handfeel_review"])

        prompt_zh = server.handle_request({
            "jsonrpc": "2.0",
            "id": 31,
            "method": "prompts/get",
            "params": {"name": "write_rhythm_report", "arguments": {"period": "weekly", "end_date": "2026-08-15"}},
        })
        text_zh = prompt_zh["result"]["messages"][0]["content"]["text"]
        self.assertIn("AB-LINE/0", text_zh)
        self.assertIn("2026-08-15", text_zh)

        res_list = server.handle_request({"jsonrpc": "2.0", "id": 32, "method": "resources/list", "params": {}})
        uris = [r["uri"] for r in res_list["result"]["resources"]]
        self.assertIn("rhythm://spec/report-prompt", uris)
        res_read = server.handle_request({
            "jsonrpc": "2.0",
            "id": 33,
            "method": "resources/read",
            "params": {"uri": "rhythm://spec/report-prompt"},
        })
        self.assertIn("AB-VOICE/8", res_read["result"]["contents"][0]["text"])

    def test_missing_database_returns_friendly_tool_error(self):
        with tempfile.TemporaryDirectory() as empty_dir:
            server = MCPServer(db_path=Path(empty_dir) / "tracker.db", data_dir=Path(empty_dir))
            resp = server.handle_request({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_overview", "arguments": {}},
            })
            self.assertTrue(resp["result"]["isError"])
            self.assertIn("tracker.db", resp["result"]["content"][0]["text"])

    def test_supports_both_ndjson_and_content_length_framing(self):
        # Content-Length 帧测试
        msg = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping"}).encode("utf-8")
        framed = f"Content-Length: {len(msg)}\r\n\r\n".encode("ascii") + msg
        in_buf = io.BytesIO(framed)
        out_buf = io.BytesIO()
        rc = run_mcp_server(db_path=self.db_path, data_dir=self.data_dir, in_stream=in_buf, out_stream=out_buf)
        self.assertEqual(rc, 0)
        raw = out_buf.getvalue()
        self.assertTrue(raw.startswith(b"Content-Length:"))
        body = raw.split(b"\r\n\r\n", 1)[1]
        self.assertEqual(json.loads(body.decode("utf-8"))["id"], 7)

    def test_subprocess_main_mcp_stdio_roundtrip(self):
        repo_root = Path(__file__).resolve().parents[1]
        proc = subprocess.Popen(
            [sys.executable, str(repo_root / "main.py"), "--mcp", "--data-dir", str(self.data_dir)],
            cwd=str(repo_root),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_day_rhythm", "arguments": {"date": "2026-08-15"}}},
        ]
        wire = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in requests).encode("utf-8")
        out, err = proc.communicate(wire, timeout=15)
        self.assertEqual(proc.returncode, 0, err.decode("utf-8", errors="replace"))
        self.assertEqual(err, b"")
        responses = [json.loads(line) for line in out.decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(len(responses), 2)
        day_payload = json.loads(responses[1]["result"]["content"][0]["text"])
        self.assertTrue(day_payload["ok"])
        self.assertEqual(day_payload["date"], "2026-08-15")
        self.assertGreater(day_payload["rhythm_profile"]["time_layers"]["engaged_minutes"], 0)

    def test_public_client_config_and_http_mcp_endpoint(self):
        frozen_cfg = build_mcp_client_config(r"C:\Apps\Kouxian\InteractionRhythm.exe", is_frozen=True)
        parsed = json.loads(frozen_cfg["mcp_servers_json"])
        entry = parsed["mcpServers"]["digital-rhythm"]
        self.assertEqual(entry["args"], ["--mcp"])
        self.assertTrue(entry["command"].endswith("InteractionRhythm.exe"))
        self.assertIn('args = ["--mcp"]', frozen_cfg["codex_toml"])
        boot_zh = frozen_cfg["agent_bootstrap_prompt_zh"]
        boot_en = frozen_cfg["agent_bootstrap_prompt_en"]
        for needle in ("InteractionRhythm.exe", "--mcp", "第一步", "第二步", "第三步", "AB-LINE/0", "AB-VOICE/8", "开场全貌汇总", "12 处", "积极分段"):
            self.assertIn(needle, boot_zh)
        for needle in ("InteractionRhythm.exe", "--mcp", "Step 1", "Step 2", "Step 3", "AB-LINE/0", "AB-VOICE/8", "paragraph breaks"):
            self.assertIn(needle, boot_en)

        db = DB(self.db_path)
        server = StatsServer(db, port=0)
        server.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{server.port}/api/mcp/config", timeout=3) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(data["ok"])
            self.assertIn("mcp_servers_json", data)
            self.assertIn("AB-LINE/0", data["report_prompt_zh"])
            self.assertIn("第一步", data["agent_bootstrap_prompt_zh"])
            self.assertIn("AB-VOICE/8", data["agent_bootstrap_prompt_zh"])

            # 确认旧邮箱接口已彻底下线
            root = urllib.request.urlopen(f"http://127.0.0.1:{server.port}/", timeout=2)
            cookie = root.headers.get("Set-Cookie", "").split(";", 1)[0]
            root.close()
            req = urllib.request.Request(
                f"http://127.0.0.1:{server.port}/api/email-reports",
                data=b'{"action":"status"}',
                headers={
                    "Content-Type": "application/json",
                    "Cookie": cookie,
                    "Origin": f"http://127.0.0.1:{server.port}",
                },
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(req, timeout=2)
            self.assertEqual(exc.exception.code, 404)
        finally:
            server.stop()
            db.close()


if __name__ == "__main__":
    unittest.main()
