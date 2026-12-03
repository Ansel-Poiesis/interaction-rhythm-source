"""回归测试：跨零点/锁屏底座、零闪烁热保活、L1/L2 节律分析引擎与 L3 工具下钻 Agent。"""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from db import DB
from interaction_rhythm.agent_observations import build_observation_feed
from interaction_rhythm.observations import InteractionBucket
from interaction_rhythm.rhythm_analytics import (
    build_day_rhythm_profile,
    build_week_rhythm_profile,
    classify_day_rung,
    classify_density_band,
    compact_day_profile_for_ai,
    compact_week_profile_for_ai,
    tool_get_app_history,
    tool_get_day_switches,
    tool_get_period_comparison,
    tool_get_wave_detail,
)
from interaction_rhythm.windows_system_events import (
    GUID_CONSOLE_DISPLAY_STATE,
    PBT_POWERSETTINGCHANGE,
    WM_POWERBROADCAST,
    _decode_power_setting_change,
    normalize_system_event,
)
import mimo_client
from monitor import SystemStateMonitor
from stats import StatsServer
from window import WindowAPI


def _seed_rich_day(db: DB, date_str: str) -> None:
    """构造典型工作日数据：跨零点驻留 + LockApp 干扰 + 两个连续波次 + A↔B 往返回路 + 静默挂机。"""
    day = datetime.strptime(date_str, "%Y-%m-%d")
    tz8 = timezone(timedelta(hours=8))

    # 1. 跨零点带 +08:00 前台区间（前一天 23:50 到当天 00:30），验证无 -8h/+8h 漂移
    prev_end = datetime(day.year, day.month, day.day, 0, 30, 0, tzinfo=tz8)
    prev_start = prev_end - timedelta(minutes=40)
    db.add_foreground_interval("Antigravity.exe", "", prev_start, prev_end)

    # 2. LockApp.exe 锁屏壳 3 小时前台（必须被全部查询排除）
    db.add_foreground_interval(
        "LockApp.exe", "",
        datetime(day.year, day.month, day.day, 2, 0, 0, tzinfo=tz8),
        datetime(day.year, day.month, day.day, 5, 0, 0, tzinfo=tz8),
    )

    # 3. 波次 1：09:00-10:00 Antigravity 高密产出 + 与 Chrome 往返 14 次
    t = datetime(day.year, day.month, day.day, 9, 0, 0, tzinfo=tz8)
    for idx in range(14):
        seg_a_end = t + timedelta(seconds=150)
        seg_b_end = seg_a_end + timedelta(seconds=25)
        db.add_foreground_interval("Antigravity.exe", "", t, seg_a_end)
        db.add_foreground_interval("chrome.exe", "", seg_a_end, seg_b_end)
        t = seg_b_end
    db.add_foreground_interval(
        "Antigravity.exe", "",
        t, datetime(day.year, day.month, day.day, 10, 0, 0, tzinfo=tz8),
    )
    for m in range(60):
        ts = datetime(day.year, day.month, day.day, 9, m, 10, tzinfo=tz8)
        db.add_interaction_bucket(InteractionBucket(
            started_at=ts,
            ended_at=ts + timedelta(seconds=1),
            app="Antigravity.exe",
            path="",
            keyboard_down_count=85,
            mouse_button_count=5,
            scroll_event_count=2,
        ))

    # 4. 10:00-12:00 静默挂机 120 分钟（前台在 chrome.exe，但无任何输入）
    db.add_foreground_interval(
        "chrome.exe", "",
        datetime(day.year, day.month, day.day, 10, 0, 0, tzinfo=tz8),
        datetime(day.year, day.month, day.day, 12, 0, 0, tzinfo=tz8),
    )

    # 5. 波次 2：14:00-14:30 Chrome 浏览查阅（滚轮+点击主导，与波次 1 间隔 >10m）
    db.add_foreground_interval(
        "chrome.exe", "",
        datetime(day.year, day.month, day.day, 14, 0, 0, tzinfo=tz8),
        datetime(day.year, day.month, day.day, 14, 30, 0, tzinfo=tz8),
    )
    for m in range(30):
        ts = datetime(day.year, day.month, day.day, 14, m, 5, tzinfo=tz8)
        db.add_interaction_bucket(InteractionBucket(
            started_at=ts,
            ended_at=ts + timedelta(seconds=1),
            app="chrome.exe",
            path="",
            keyboard_down_count=3,
            mouse_button_count=12,
            scroll_event_count=35,
        ))

    # 健康覆盖
    db.add_observation_segment(
        "collector", "running",
        datetime(day.year, day.month, day.day, 0, 0, 0, tzinfo=tz8),
        datetime(day.year, day.month, day.day, 23, 59, 0, tzinfo=tz8),
    )


def _seed_history_days(db: DB, target_date: str, days: int = 10) -> None:
    """灌入前 N 天基线样本，使 28 日恒等分解稳定激活。"""
    base = datetime.strptime(target_date, "%Y-%m-%d")
    tz8 = timezone(timedelta(hours=8))
    for offset in range(1, days + 1):
        d = base - timedelta(days=offset)
        db.add_foreground_interval(
            "Antigravity.exe", "",
            datetime(d.year, d.month, d.day, 10, 0, 0, tzinfo=tz8),
            datetime(d.year, d.month, d.day, 11, 0, 0, tzinfo=tz8),
        )
        for m in range(45):
            ts = datetime(d.year, d.month, d.day, 10, m, 0, tzinfo=tz8)
            db.add_interaction_bucket(InteractionBucket(
                started_at=ts,
                ended_at=ts + timedelta(seconds=1),
                app="Antigravity.exe",
                path="",
                keyboard_down_count=40,
                mouse_button_count=4,
                scroll_event_count=2,
            ))
        db.add_observation_segment(
            "collector", "running",
            datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=tz8),
            datetime(d.year, d.month, d.day, 23, 59, 0, tzinfo=tz8),
        )


class DataFoundationRegressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(Path(self.tmp.name) / "tracker.db")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_midnight_crossing_tz_and_lockapp_exclusion(self):
        import db as db_mod

        _seed_rich_day(self.db, "2026-08-10")
        tz8_now = datetime(2026, 8, 10, 18, 0, 0, tzinfo=timezone(timedelta(hours=8)))
        with mock.patch.object(db_mod, "local_now", return_value=tz8_now):
            metrics = self.db.day_metrics("2026-08-10")
            apps = {a["app"]: a for a in self.db.app_chart("2026-08-10")}
            week = self.db.week_summary("2026-08-10", 1)

        # LockApp.exe 必须被排除，但原始行保留在库中未删除
        self.assertNotIn("LockApp.exe", apps)
        raw_lock = self.db._conn.execute(
            "SELECT COUNT(*) FROM foreground_intervals WHERE process_name='LockApp.exe'"
        ).fetchone()[0]
        self.assertEqual(raw_lock, 1)

        # Antigravity 当日有效前台：00:00-00:30 (1800s) + 09:00-10:00 扣除 14×25s Chrome (3250s) = 5050s
        self.assertIn("Antigravity.exe", apps)
        self.assertGreaterEqual(apps["Antigravity.exe"]["seconds"], 4900)
        self.assertLessEqual(apps["Antigravity.exe"]["seconds"], 5200)
        self.assertGreater(apps["Antigravity.exe"]["response_density"], 0)

        # 总前台不应包含 3 小时 LockApp (10800s)
        # 当日真实非锁屏总前台 = 1800(跨零点) + 3600(09-10) + 7200(10-12) + 1800(14-14:30) = 14400s
        self.assertGreaterEqual(metrics["foreground_seconds"], 14000)
        self.assertLessEqual(metrics["foreground_seconds"], 14600)
        self.assertEqual(week["foreground_seconds"], metrics["foreground_seconds"])

    def test_display_off_power_event_and_system_state_transition(self):
        import ctypes
        from interaction_rhythm.windows_system_events import POWERBROADCAST_SETTING

        off_buf = (ctypes.c_byte * (ctypes.sizeof(POWERBROADCAST_SETTING) + 4))()
        setting = POWERBROADCAST_SETTING.from_buffer(off_buf)
        setting.PowerSetting = GUID_CONSOLE_DISPLAY_STATE
        setting.DataLength = 4
        setting.Data[0] = 0
        off_evt = normalize_system_event(WM_POWERBROADCAST, PBT_POWERSETTINGCHANGE, ctypes.addressof(off_buf))
        self.assertIsNotNone(off_evt)
        self.assertEqual(off_evt.kind, "display_off")
        setting.Data[0] = 1
        on_evt = normalize_system_event(WM_POWERBROADCAST, PBT_POWERSETTINGCHANGE, ctypes.addressof(off_buf))
        self.assertIsNotNone(on_evt)
        self.assertEqual(on_evt.kind, "display_on")
        self.assertIsNone(_decode_power_setting_change(0))

        class FakeDB:
            def __init__(self):
                self.states = []

            def record_collector_state(self, comp, st, *_args, **_kwargs):
                self.states.append((comp, st))

            def add_observation_segment(self, *_args, **_kwargs):
                pass

        mon = SystemStateMonitor(FakeDB(), lambda: True)
        now = datetime(2026, 8, 10, 12, 0, 0)
        mon._initialize(now, 10.0, "running")
        mon._handle_windows_event(off_evt.kind, now + timedelta(seconds=5), 15.0)
        self.assertEqual(mon._state, "sleeping")
        self.assertTrue(mon._display_off)
        with mock.patch("monitor._desktop_state", return_value="running"):
            mon._handle_windows_event(on_evt.kind, now + timedelta(seconds=65), 75.0)
        self.assertEqual(mon._state, "running")
        self.assertFalse(mon._display_off)


class WarmHideAndBootstrapTests(unittest.TestCase):
    def test_window_api_warm_hide_timer_cancel_and_auto_exit(self):
        class FakeWin:
            def __init__(self):
                self.hidden = True
                self.destroyed = False

            def show(self):
                self.hidden = False

            def hide(self):
                self.hidden = True

            def destroy(self):
                self.destroyed = True

        exited = threading.Event()
        win = FakeWin()

        def _on_destroy():
            win.destroyed = True
            exited.set()

        win.destroy = _on_destroy
        api = WindowAPI(
            win,
            close_action="exit",
            initial_theme="dark",
            idle_exit_seconds=0.08,
            reveal_on_ready=True,
        )
        api._get_hwnd = lambda: None
        api._reveal_callback = win.show

        # reveal 仅展示一次，并取消空闲定时器
        self.assertTrue(api.reveal())
        self.assertFalse(win.hidden)

        # close() 在热保活模式下先隐藏并挂载定时器；超时前取消则不退出
        api.close()
        self.assertTrue(win.hidden)
        time.sleep(0.02)
        api.cancel_idle_exit()
        time.sleep(0.12)
        self.assertFalse(exited.is_set())

        # 再次隐藏且不唤起 -> 超过 idle_exit_seconds 后自动 destroy 释放 WebView2
        api.hide_for_warm_cache()
        self.assertTrue(exited.wait(timeout=1.0))
        self.assertTrue(win.destroyed)

    def test_index_html_injects_non_secret_bootstrap_before_stylesheet(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = DB(Path(tmp) / "tracker.db")
            server = StatsServer(db, port=0)
            server.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{server.port}/", timeout=2) as resp:
                    html = resp.read().decode("utf-8")
            finally:
                server.stop()
                db.close()

        self.assertIn("window.__DR_BOOTSTRAP__", html)
        self.assertLess(html.index("window.__DR_BOOTSTRAP__"), html.index('href="/style.css"'))
        self.assertNotIn("ai_api_key", html)


class RhythmAnalyticsAndL3AgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DB(Path(self.tmp.name) / "tracker.db")
        _seed_history_days(self.db, "2026-08-10", days=10)
        _seed_rich_day(self.db, "2026-08-10")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_l1_day_profile_layers_waves_loops_and_l2_signals(self):
        self.assertEqual(classify_density_band(140), "frenzy")
        self.assertEqual(classify_density_band(60), "flowing")
        self.assertEqual(classify_density_band(10), "leisure")
        self.assertEqual(classify_day_rung(26000)["id"], "frenzy")
        self.assertEqual(classify_day_rung(4000)["id"], "rest")

        profile = build_day_rhythm_profile(self.db, "2026-08-10")
        tl = profile["time_layers"]
        # 墙钟 ~240m (跨零点30 + 60 + 120静默 + 30)，有效输入 = 90m，静默剔除应明显 > 100m
        self.assertGreater(tl["wall_foreground_minutes"], 220)
        self.assertEqual(tl["engaged_minutes"], 90)
        self.assertGreaterEqual(tl["present_minutes"], tl["engaged_minutes"])
        self.assertGreater(tl["silent_dwell_minutes"], 100)
        self.assertLess(tl["present_minutes"], tl["wall_foreground_minutes"])

        # 应精确切分出 2 个真实波次（09:00-10:00 与 14:00-14:30）
        self.assertEqual(profile["wave_count"], 2)
        self.assertEqual(profile["work_waves"][0]["dominant_app"], "Antigravity.exe")
        self.assertEqual(profile["work_waves"][0]["state_band"], "flowing")
        self.assertEqual(profile["work_waves"][1]["dominant_app"], "chrome.exe")

        # 通道指纹角色区分
        roles = {a["app"]: a["role"] for a in profile["app_fingerprints"]}
        self.assertEqual(roles["Antigravity.exe"], "产出主力")
        self.assertEqual(roles["chrome.exe"], "浏览查阅")

        # A↔B 往返回路（Antigravity ↔ chrome 14 次，中位停留 25s）
        loops = profile["workflow"]["top_loops"]
        self.assertTrue(loops)
        self.assertEqual(loops[0]["origin"], "Antigravity.exe")
        self.assertEqual(loops[0]["hub"], "chrome.exe")
        self.assertGreaterEqual(loops[0]["count"], 12)
        self.assertAlmostEqual(loops[0]["median_hub_seconds"], 25.0, delta=2.0)

        # 28 日恒等分解（当天 5190 键 vs 前 10 天中位 1800 键 -> ~2.88x）
        decomp = profile["personal_comparison"]["decomposition"]
        self.assertGreater(decomp["volume_factor"], 2.0)
        self.assertGreater(decomp["density_factor"], 1.0)

        # L2 显著信号最多 4 条，且含主波次 / 偏离 / 回路
        signals = profile["salient_signals"]
        self.assertTrue(1 <= len(signals) <= 4)

        # 隐藏应用脱敏 + 出站裁剪无 window 字段
        masked = build_day_rhythm_profile(self.db, "2026-08-10", hidden_apps=["Antigravity"])
        self.assertNotIn("Antigravity", json.dumps(compact_day_profile_for_ai(masked), ensure_ascii=False))
        self.assertNotIn("window", json.dumps(compact_day_profile_for_ai(profile), ensure_ascii=False))

    def test_l1_week_profile_and_four_readonly_tools(self):
        week = build_week_rhythm_profile(self.db, "2026-08-10", 7)
        self.assertEqual(week["observed_days"], 7)
        self.assertNotIn("window", json.dumps(compact_week_profile_for_ai(week), ensure_ascii=False))

        wave = tool_get_wave_detail(self.db, "2026-08-10", "09:00", "10:00")
        self.assertEqual(wave["engaged_minutes"], 60)
        self.assertTrue(wave["five_min_slices"])
        self.assertNotIn("window", json.dumps(wave, ensure_ascii=False))

        hist = tool_get_app_history(self.db, "Antigravity", "2026-08-10", 14)
        self.assertGreaterEqual(hist["active_days"], 10)
        self.assertNotIn("window", json.dumps(hist, ensure_ascii=False))

        comp = tool_get_period_comparison(self.db, "2026-08-10", 28)
        self.assertGreaterEqual(comp["overall"]["n_days"], 10)
        self.assertNotIn("window", json.dumps(comp, ensure_ascii=False))

        sw = tool_get_day_switches(self.db, "2026-08-10", 5)
        self.assertTrue(sw["top_loops"])

        # 周报出站白名单接实库同样不能含 "window"
        feed = build_observation_feed(self.db, "2026-08-10")
        outbound = mimo_client.agent_evidence_payload(feed, db=self.db)
        self.assertIn("week_rhythm", outbound)
        self.assertNotIn("window", json.dumps(outbound, ensure_ascii=False))

    def test_l3_agent_multi_round_tool_calling_and_grounding(self):
        requests_seen = []

        class MockOpenAIHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                requests_seen.append(body)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                if len(requests_seen) == 1:
                    # 第 1 轮：主动调用 2 个本地只读下钻工具
                    resp = {
                        "choices": [{
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "get_wave_detail",
                                            "arguments": json.dumps({
                                                "date": "2026-08-10",
                                                "start_hhmm": "09:00",
                                                "end_hhmm": "10:00",
                                            }),
                                        },
                                    },
                                    {
                                        "id": "call_2",
                                        "type": "function",
                                        "function": {
                                            "name": "get_app_history",
                                            "arguments": json.dumps({
                                                "app_name": "Antigravity",
                                                "end_date": "2026-08-10",
                                                "days": 14,
                                            }),
                                        },
                                    },
                                ],
                            }
                        }]
                    }
                else:
                    # 第 2 轮：核实已收到 tool 回传后，输出落地 JSON 结论
                    final_json = {
                        "conclusion": "今天落在正常工作低段，键盘 5190 次，主要集中在 09:00-10:00 的高密波次。",
                        "findings": [
                            {
                                "text": "09:00-10:00 在 Antigravity 持续有效输入 60 分钟，键盘密度 85 键/分。",
                                "fact_ids": ["2026-08-10:keyboard", "2026-08-10:hourly-distribution"],
                                "theory_ids": [],
                                "confidence": "high",
                            },
                            {
                                "text": "期间与 chrome 往返 14 次，中位停留 25 秒，看起来像是边写边查。",
                                "fact_ids": ["2026-08-10:foreground"],
                                "theory_ids": [],
                                "confidence": "medium",
                            },
                        ],
                        "reflection_questions": ["想起上午 09:00-10:00 那段高频切换时，手头在核对什么资料吗？"],
                        "suggestions": ["下次高密波次结束后可以留 5 分钟收口，再进入浏览段。"],
                        "references": [],
                    }
                    resp = {
                        "choices": [{
                            "message": {
                                "role": "assistant",
                                "content": json.dumps(final_json, ensure_ascii=False),
                            }
                        }]
                    }
                self.wfile.write(json.dumps(resp, ensure_ascii=False).encode("utf-8"))

            def log_message(self, *_args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), MockOpenAIHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            cfg = SimpleNamespace(
                provider="openai",
                base_url=f"http://127.0.0.1:{server.server_port}/v1",
                model="fixture-agent-model",
                api_key="test-key",
                cloud_enabled=True,
                thinking_enabled=False,
                timeout=10,
            )
            with mock.patch.object(mimo_client, "load_ai_config", return_value=cfg):
                result = mimo_client.mimo_day_replay(self.db, "2026-08-10")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertTrue(result["model_used"])
        self.assertFalse(result["fallback"])
        self.assertEqual(len(requests_seen), 2)
        self.assertEqual(len(requests_seen[0].get("tools") or []), 4)
        tool_msgs = [m for m in requests_seen[1]["messages"] if m.get("role") == "tool"]
        self.assertEqual(len(tool_msgs), 2)
        self.assertEqual(len(result["tool_trace"]), 2)
        self.assertEqual(result["grounding"]["tool_calls_used"], 2)
        self.assertGreaterEqual(result["grounding"]["verified_ratio"], 0.8)
        self.assertIn("rhythm_profile", result)

    def test_l3_agent_falls_back_gracefully_when_provider_rejects_tools(self):
        calls = []

        class NoToolsHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                calls.append(body)
                if "tools" in body:
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":"tools not supported"}')
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                ok_json = {
                    "conclusion": "今天键盘 5190 次，节奏清晰。",
                    "findings": [{"text": "上午 09:00-10:00 是主要连续波次。", "fact_ids": ["2026-08-10:keyboard"]}],
                    "reflection_questions": ["当时上午那段节奏是否比较顺畅？"],
                    "suggestions": [],
                    "references": [],
                }
                self.wfile.write(json.dumps({
                    "choices": [{"message": {"content": json.dumps(ok_json, ensure_ascii=False)}}]
                }).encode("utf-8"))

            def log_message(self, *_args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), NoToolsHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            cfg = SimpleNamespace(
                provider="openai",
                base_url=f"http://127.0.0.1:{server.server_port}/v1",
                model="no-tools-model",
                api_key="test-key",
                cloud_enabled=True,
                thinking_enabled=False,
                timeout=10,
            )
            with mock.patch.object(mimo_client, "load_ai_config", return_value=cfg):
                result = mimo_client.mimo_day_replay(self.db, "2026-08-10")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertTrue(result["model_used"])
        self.assertFalse(result["fallback"])
        self.assertEqual(len(calls), 2)
        self.assertIn("tools", calls[0])
        self.assertNotIn("tools", calls[1])

    def test_upgraded_deterministic_fallback_preserves_provenance(self):
        ctx = mimo_client._compact_day_context(self.db, "2026-08-10")
        fb = mimo_client._factual_replay(ctx, "offline")
        self.assertTrue(fb["fallback"])
        self.assertIn("rhythm_profile", fb)
        self.assertIn("在场约", fb["conclusion"])
        for s in fb["sentences"]:
            self.assertTrue(s["fact_ids"])
            self.assertTrue(s["metric_ids"])
            self.assertIn(s["claim_id"][0], "AQU")

    def test_compact_day_profile_retains_afternoon_and_evening_major_waves(self):
        from interaction_rhythm.rhythm_analytics import compact_day_profile_for_ai

        synthetic_waves = [
            {"start": f"{7 + i:02d}:00", "end": f"{7 + i:02d}:03", "span_minutes": 3, "engaged_minutes": 2, "keyboard": 10, "kb_density": 5.0, "state_label": "浏览休整", "channel_mode": "浏览查阅", "dominant_app_name": "Chrome", "switches": 2}
            for i in range(10)
        ] + [
            {"start": "18:00", "end": "20:00", "span_minutes": 120, "engaged_minutes": 110, "keyboard": 9500, "kb_density": 86.4, "state_label": "流畅手感", "channel_mode": "产出主力", "dominant_app_name": "Antigravity", "switches": 40},
            {"start": "21:30", "end": "23:10", "span_minutes": 100, "engaged_minutes": 92, "keyboard": 8100, "kb_density": 88.0, "state_label": "流畅手感", "channel_mode": "产出主力", "dominant_app_name": "Antigravity", "switches": 25},
            {"start": "23:20", "end": "23:22", "span_minutes": 2, "engaged_minutes": 2, "keyboard": 5, "kb_density": 2.5, "state_label": "浏览休整", "channel_mode": "浏览查阅", "dominant_app_name": "Chrome", "switches": 1},
            {"start": "23:30", "end": "23:55", "span_minutes": 25, "engaged_minutes": 24, "keyboard": 2600, "kb_density": 108.3, "state_label": "火力全开", "channel_mode": "产出主力", "dominant_app_name": "Antigravity", "switches": 12},
        ]
        compact = compact_day_profile_for_ai({"work_waves": synthetic_waves, "wave_count": len(synthetic_waves)})
        starts = [w["start"] for w in compact["work_waves"]]
        self.assertEqual(len(starts), 12)
        self.assertIn("18:00", starts)
        self.assertIn("21:30", starts)
        self.assertIn("23:30", starts)
        self.assertEqual(starts, sorted(starts))


if __name__ == "__main__":
    unittest.main()
