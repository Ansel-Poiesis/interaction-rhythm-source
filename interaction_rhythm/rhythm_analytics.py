"""L1 确定性节律特征引擎、L2 显著性筛选器与 L3 Agent 只读下钻工具。

统一接入运行时分析底座：
- 四层时长拆分（窗口前台 / 在场时长 / 有效输入分钟 / 键盘分钟 + 静默挂机剥离）
- 真实连续工作波次切分（按 >=10 分钟无交互断块，取代 4 小时死块）
- AB-LINE/0 绝对正常线（15 分钟刻钟五档密度 + 日键量五档）与 28 日个人参照恒等分解
- 应用通道指纹（键盘/点击/滚轮结构）与主干 A↔B 往返回路
- L2 显著性排序器（只挑最值得说的 Top 3-4 强信号，屏蔽平庸噪音）
- 4 个低延迟只读下钻工具供 L3 Agent 在分析时按需调取局部证据

隐私边界：绝不读取或输出按键文本、鼠标坐标、窗口标题、可执行路径或屏幕内容。
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta
import statistics
from typing import Any

from interaction_rhythm.observations import local_now

_LOCK_PROCESSES = frozenset({"lockapp.exe", "logonui.exe"})
_LOCK_PROCESSES_SQL = "('lockapp.exe', 'logonui.exe')"

WAVE_GAP_MINUTES = 10
PRESENT_TAIL_BUFFER_SECONDS = 180.0  # 每次交互后保留最多 3 分钟自然阅读/思考缓冲

# AB-LINE/0 窗口密度五档（键 / 有效输入分钟）
STATE_BAND_ORDER = ("frenzy", "full_throttle", "flowing", "steady", "transition", "leisure")
STATE_BAND_LABELS = {
    "frenzy": "疯魔手感",
    "full_throttle": "火力全开",
    "flowing": "流畅手感",
    "steady": "稳健输入",
    "transition": "过渡轻触",
    "leisure": "浏览休整",
}
DENSE_BANDS = frozenset({"frenzy", "full_throttle", "flowing"})

# AB-LINE/0 日键量五档
DAY_RUNG_LABELS = {
    "frenzy": "极高强度（疯魔档）",
    "elite": "高强度（头排档）",
    "prolific": "正常工作·上段",
    "normal": "正常工作·低段",
    "rest": "轻量休整",
}


def classify_density_band(kb_per_engaged_min: float) -> str:
    if kb_per_engaged_min >= 130:
        return "frenzy"
    if kb_per_engaged_min >= 100:
        return "full_throttle"
    if kb_per_engaged_min >= 50:
        return "flowing"
    if kb_per_engaged_min >= 25:
        return "steady"
    if kb_per_engaged_min >= 15:
        return "transition"
    return "leisure"


def classify_day_rung(keyboard_count: int) -> dict[str, Any]:
    kb = int(keyboard_count or 0)
    if kb >= 25000:
        rung = "frenzy"
    elif kb >= 15000:
        rung = "elite"
    elif kb >= 10000:
        rung = "prolific"
    elif kb >= 5000:
        rung = "normal"
    else:
        rung = "rest"
    return {"id": rung, "label": DAY_RUNG_LABELS[rung], "keyboard": kb}


def _normalize_hidden(hidden_apps) -> set[str]:
    return {
        str(v or "").strip().lower().removesuffix(".exe")
        for v in (hidden_apps or ())
        if str(v or "").strip()
    }


def _display_name(db, app: str, hidden_set: set[str], alias_map: dict[str, str], labels: dict[str, str]) -> str:
    raw = str(app or "").strip()
    if not raw:
        return "未知应用"
    key = raw.lower().removesuffix(".exe")
    if key in hidden_set:
        if key not in alias_map:
            alias_map[key] = f"[隐藏应用 {len(alias_map) + 1}]"
        return alias_map[key]
    label = str(labels.get(raw) or "").strip()
    try:
        base = db._app_display_name(raw)
    except Exception:
        base = raw[:-4] if raw.lower().endswith(".exe") else raw
    return f"{base}（{label}）" if label and label != base else base


def _parse_local_naive(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts)[:19])
        return dt.replace(tzinfo=None)
    except ValueError:
        return None


def _percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    frac = pos - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


def _merge_ranges(ranges: list[tuple[float, float]]) -> list[tuple[float, float]]:
    if not ranges:
        return []
    ordered = sorted((s, e) for s, e in ranges if e > s)
    if not ordered:
        return []
    merged = [ordered[0]]
    for s, e in ordered[1:]:
        ps, pe = merged[-1]
        if s <= pe:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def _intersect_length(a: list[tuple[float, float]], b: list[tuple[float, float]]) -> float:
    """计算两组已合并闭区间列表的交集总长度（秒）。"""
    i = j = 0
    total = 0.0
    while i < len(a) and j < len(b):
        lo = max(a[i][0], b[j][0])
        hi = min(a[i][1], b[j][1])
        if hi > lo:
            total += hi - lo
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return total


def _day_bounds(date_str: str) -> tuple[datetime, datetime, str, str]:
    day = datetime.strptime(date_str, "%Y-%m-%d").replace(hour=0, minute=0, second=0, microsecond=0)
    nxt = day + timedelta(days=1)
    return day, nxt, day.strftime("%Y-%m-%dT00:00:00"), nxt.strftime("%Y-%m-%dT00:00:00")


def _load_day_minute_buckets(db, date_str: str) -> list[tuple[int, str, int, int, int]]:
    """返回 [(minute_of_day 0..1439, process_name, kb, click, scroll), ...]"""
    day_dt, _nxt, lo, hi = _day_bounds(date_str)
    rows = db._conn.execute(
        "SELECT substr(started_at, 12, 5) AS hm, process_name, "
        "  SUM(keyboard_down_count), SUM(mouse_button_count), SUM(scroll_event_count) "
        "FROM interaction_buckets "
        "WHERE started_at >= ? AND started_at < ? "
        "GROUP BY hm, process_name ORDER BY hm",
        (lo, hi),
    ).fetchall()
    out = []
    if rows:
        for hm, proc, kb, mc, ms in rows:
            if not hm or len(hm) < 5:
                continue
            try:
                m = int(hm[:2]) * 60 + int(hm[3:5])
            except ValueError:
                continue
            kb, mc, ms = int(kb or 0), int(mc or 0), int(ms or 0)
            if kb + mc + ms <= 0:
                continue
            if str(proc or "").lower() in _LOCK_PROCESSES:
                continue
            out.append((m, str(proc or ""), kb, mc, ms))
        return out

    # pre-v2 回退：app_interactions
    legacy = db._conn.execute(
        "SELECT substr(ts, 12, 5) AS hm, app, SUM(keyboard), SUM(mouse) "
        "FROM app_interactions WHERE ts >= ? AND ts < ? GROUP BY hm, app ORDER BY hm",
        (lo, hi),
    ).fetchall()
    for hm, app, kb, mouse in legacy:
        if not hm or len(hm) < 5:
            continue
        try:
            m = int(hm[:2]) * 60 + int(hm[3:5])
        except ValueError:
            continue
        kb, mouse = int(kb or 0), int(mouse or 0)
        if kb + mouse <= 0:
            continue
        if str(app or "").lower() in _LOCK_PROCESSES:
            continue
        out.append((m, str(app or ""), kb, mouse, 0))
    return out


def _load_day_foreground(db, date_str: str) -> list[tuple[str, float, float]]:
    """返回当日剪裁后的非锁屏前台区间 [(process_name, start_sec, end_sec)]（相对当天 00:00 的秒数 0..86400）。"""
    day_dt, nxt_dt, lo, hi = _day_bounds(date_str)
    pad_lo = (day_dt - timedelta(days=1)).strftime("%Y-%m-%d")
    pad_hi = (nxt_dt + timedelta(days=1)).strftime("%Y-%m-%d")
    now_local = datetime.now()
    cap_dt = min(nxt_dt, now_local) if date_str == now_local.strftime("%Y-%m-%d") else nxt_dt

    use_end = True
    try:
        use_end = db._prefer_end_index("foreground_intervals", "started_at", "ended_at", date_str)
    except Exception:
        pass
    fg_start_expr = "+started_at" if use_end else "started_at"
    fg_end_expr = "ended_at" if use_end else "+ended_at"
    rows = db._conn.execute(
        "SELECT process_name, started_at, ended_at FROM foreground_intervals "
        f"WHERE health_state='running' AND LOWER(process_name) NOT IN {_LOCK_PROCESSES_SQL} "
        f"AND {fg_start_expr} < ? AND {fg_end_expr} > ? ORDER BY started_at",
        (pad_hi, pad_lo),
    ).fetchall()
    if not rows:
        rows = db._conn.execute(
            "SELECT app, start, COALESCE(end, ?) FROM app_usage "
            f"WHERE LOWER(app) NOT IN {_LOCK_PROCESSES_SQL} "
            "AND start < ? AND COALESCE(end, ?) > ? ORDER BY start",
            (cap_dt.isoformat(timespec="seconds"), hi, cap_dt.isoformat(timespec="seconds"), lo),
        ).fetchall()

    clipped: list[tuple[str, float, float]] = []
    for proc, s_raw, e_raw in rows:
        s_dt = _parse_local_naive(s_raw)
        e_dt = _parse_local_naive(e_raw) or cap_dt
        if not s_dt or not e_dt:
            continue
        s_clip = max(s_dt, day_dt)
        e_clip = min(e_dt, cap_dt)
        if e_clip <= s_clip:
            continue
        s_sec = (s_clip - day_dt).total_seconds()
        e_sec = (e_clip - day_dt).total_seconds()
        name = str(proc or "")
        if clipped and clipped[-1][0] == name and s_sec - clipped[-1][2] <= 1.5:
            clipped[-1] = (name, clipped[-1][1], max(e_sec, clipped[-1][2]))
        else:
            clipped.append((name, s_sec, e_sec))
    return clipped


def _hhmm(minute: int) -> str:
    m = max(0, min(1439, int(minute)))
    return f"{m // 60:02d}:{m % 60:02d}"


def _classify_app_role(kb_share: float, click_share: float, scroll_share: float, kb_density: float, engaged_min: int) -> str:
    if engaged_min <= 0:
        return "静默驻留"
    if kb_share >= 0.55 and kb_density >= 25:
        return "产出主力"
    if scroll_share >= 0.45 or (kb_share < 0.15 and (scroll_share + click_share) >= 0.85):
        return "浏览查阅"
    if click_share >= 0.45:
        return "点选协作"
    if kb_share >= 0.35:
        return "混合产出"
    return "轻量交互"


def _extract_workflow_loops(
    fg_seq: list[tuple[str, float, float]],
    db,
    hidden_set: set[str],
    alias_map: dict[str, str],
    labels: dict[str, str],
    top_n: int = 5,
) -> dict[str, Any]:
    if not fg_seq:
        return {"total_switches": 0, "median_dwell_seconds": None, "top_loops": []}
    dwells = [e - s for _, s, e in fg_seq if e - s >= 2.0]
    switches = 0
    pair_counts: Counter[tuple[str, str]] = Counter()
    pair_hub_dwell: dict[tuple[str, str], list[float]] = defaultdict(list)

    for prev, curr in zip(fg_seq, fg_seq[1:]):
        if prev[0] != curr[0] and curr[1] - prev[2] <= 5.0:
            switches += 1

    for a, b, c in zip(fg_seq, fg_seq[1:], fg_seq[2:]):
        if (
            a[0] != b[0]
            and c[0] == a[0]
            and b[1] - a[2] <= 5.0
            and c[1] - b[2] <= 5.0
        ):
            hub_sec = b[2] - b[1]
            if 1.0 <= hub_sec <= 600.0:
                pair_counts[(a[0], b[0])] += 1
                pair_hub_dwell[(a[0], b[0])].append(hub_sec)

    loops = []
    for (orig, hub), count in pair_counts.most_common(top_n):
        hub_secs = pair_hub_dwell[(orig, hub)]
        loops.append({
            "origin": orig,
            "origin_name": _display_name(db, orig, hidden_set, alias_map, labels),
            "hub": hub,
            "hub_name": _display_name(db, hub, hidden_set, alias_map, labels),
            "count": int(count),
            "median_hub_seconds": round(statistics.median(hub_secs), 1) if hub_secs else 0.0,
        })
    return {
        "total_switches": switches,
        "median_dwell_seconds": round(statistics.median(dwells), 1) if dwells else None,
        "top_loops": loops,
    }


def _personal_reference_28d(db, end_date: str, days: int = 28) -> dict[str, Any]:
    """单次索引聚合查询计算前 28 天个人参考分位（键盘、总响应、有效输入分钟、平均键盘密度）。"""
    ref_end_dt = datetime.strptime(end_date, "%Y-%m-%d")
    ref_start_dt = ref_end_dt - timedelta(days=max(7, int(days)))
    lo = ref_start_dt.strftime("%Y-%m-%dT00:00:00")
    hi = ref_end_dt.strftime("%Y-%m-%dT00:00:00")
    target_is_weekend = ref_end_dt.weekday() >= 5

    rows = db._conn.execute(
        "SELECT substr(started_at, 1, 10) AS d, "
        "  COUNT(DISTINCT substr(started_at, 1, 16)) AS engaged_m, "
        "  SUM(keyboard_down_count) AS kb, "
        "  SUM(mouse_button_count) AS mc, "
        "  SUM(scroll_event_count) AS ms "
        "FROM interaction_buckets "
        "WHERE started_at >= ? AND started_at < ? "
        "AND (keyboard_down_count > 0 OR mouse_button_count > 0 OR scroll_event_count > 0) "
        f"AND LOWER(process_name) NOT IN {_LOCK_PROCESSES_SQL} "
        "GROUP BY d ORDER BY d",
        (lo, hi),
    ).fetchall()

    all_days = []
    same_group = []
    for d, eng_m, kb, mc, ms in rows:
        eng_m = int(eng_m or 0)
        kb = int(kb or 0)
        mc = int(mc or 0)
        ms = int(ms or 0)
        if eng_m < 10:
            continue
        dt = datetime.strptime(d, "%Y-%m-%d")
        item = {
            "date": d,
            "is_weekend": dt.weekday() >= 5,
            "engaged_minutes": eng_m,
            "keyboard": kb,
            "responses": kb + mc + ms,
            "kb_density": kb / eng_m if eng_m else 0.0,
        }
        all_days.append(item)
        if item["is_weekend"] == target_is_weekend:
            same_group.append(item)

    def _stats(samples: list[dict]) -> dict[str, Any]:
        if not samples:
            return {"n_days": 0}
        kbs = [s["keyboard"] for s in samples]
        resps = [s["responses"] for s in samples]
        mins = [s["engaged_minutes"] for s in samples]
        dens = [s["kb_density"] for s in samples]
        return {
            "n_days": len(samples),
            "keyboard_median": round(statistics.median(kbs)),
            "keyboard_p25": round(_percentile(kbs, 0.25) or 0),
            "keyboard_p75": round(_percentile(kbs, 0.75) or 0),
            "keyboard_p90": round(_percentile(kbs, 0.90) or 0),
            "responses_median": round(statistics.median(resps)),
            "engaged_minutes_median": round(statistics.median(mins), 1),
            "kb_density_median": round(statistics.median(dens), 1),
        }

    overall = _stats(all_days)
    calendar_group = _stats(same_group)
    stage = (
        "typical_range" if overall["n_days"] >= 14
        else ("initial_reference" if overall["n_days"] >= 7 else "facts_only")
    )
    return {
        "span_days": days,
        "stage": stage,
        "target_group": "SatSun" if target_is_weekend else "MonFri",
        "overall": overall,
        "same_calendar_group": calendar_group,
        "samples": all_days,
    }


def _compute_state_bands_15m(minute_buckets: list[tuple[int, str, int, int, int]]) -> dict[str, Any]:
    """按 AB-LINE/0 15 分钟刻钟主导应用键盘密度归集五档时间（去重有效输入分钟）。"""
    quarters: dict[int, dict[str, dict[str, Any]]] = defaultdict(lambda: defaultdict(lambda: {"kb": 0, "click": 0, "scroll": 0, "mins": set()}))
    for m, proc, kb, mc, ms in minute_buckets:
        q = m // 15
        entry = quarters[q][proc]
        entry["kb"] += kb
        entry["click"] += mc
        entry["scroll"] += ms
        entry["mins"].add(m)

    band_agg: dict[str, dict[str, Any]] = {
        b: {"band": b, "label": STATE_BAND_LABELS[b], "quarter_slots": 0, "engaged_minutes": 0, "keyboard": 0, "apps": Counter()}
        for b in STATE_BAND_ORDER
    }
    total_q_mins = 0
    for q, apps in quarters.items():
        all_mins = set().union(*(v["mins"] for v in apps.values()))
        if len(all_mins) < 3:
            continue
        dom_app, dom_info = max(apps.items(), key=lambda kv: (len(kv[1]["mins"]), kv[1]["kb"]))
        density = dom_info["kb"] / max(1, len(dom_info["mins"]))
        band = classify_density_band(density)
        b_item = band_agg[band]
        b_item["quarter_slots"] += 1
        b_item["engaged_minutes"] += len(all_mins)
        b_item["keyboard"] += sum(v["kb"] for v in apps.values())
        for app, info in apps.items():
            b_item["apps"][app] += len(info["mins"])
        total_q_mins += len(all_mins)

    dense_mins = sum(band_agg[b]["engaged_minutes"] for b in DENSE_BANDS)
    bands_list = []
    for b in STATE_BAND_ORDER:
        item = band_agg[b]
        if item["quarter_slots"] > 0:
            bands_list.append({
                "band": b,
                "label": item["label"],
                "quarter_slots": item["quarter_slots"],
                "engaged_minutes": item["engaged_minutes"],
                "keyboard": item["keyboard"],
                "share_pct": round(item["engaged_minutes"] / max(1, total_q_mins) * 100, 1),
                "top_apps": [app for app, _ in item["apps"].most_common(2)],
            })
    return {
        "qualified_minutes": total_q_mins,
        "dense_minutes": dense_mins,
        "dense_share_pct": round(dense_mins / max(1, total_q_mins) * 100, 1) if total_q_mins else 0.0,
        "bands": bands_list,
    }


def _segment_work_waves(
    minute_buckets: list[tuple[int, str, int, int, int]],
    fg_seq: list[tuple[str, float, float]],
    db,
    hidden_set: set[str],
    alias_map: dict[str, str],
    labels: dict[str, str],
) -> list[dict[str, Any]]:
    """按 >= WAVE_GAP_MINUTES 分钟静默切分真实连续工作波次。"""
    by_min: dict[int, dict[str, Any]] = {}
    for m, proc, kb, mc, ms in minute_buckets:
        slot = by_min.setdefault(m, {"kb": 0, "click": 0, "scroll": 0, "apps": Counter(), "app_kb": Counter()})
        slot["kb"] += kb
        slot["click"] += mc
        slot["scroll"] += ms
        slot["apps"][proc] += kb + mc + ms
        slot["app_kb"][proc] += kb

    active_mins = sorted(by_min.keys())
    if not active_mins:
        return []

    raw_waves: list[list[int]] = [[active_mins[0]]]
    for m in active_mins[1:]:
        if m - raw_waves[-1][-1] < WAVE_GAP_MINUTES:
            raw_waves[-1].append(m)
        else:
            raw_waves.append([m])

    waves_out = []
    for mins in raw_waves:
        start_m, end_m = mins[0], mins[-1]
        engaged = len(mins)
        kb = sum(by_min[m]["kb"] for m in mins)
        mc = sum(by_min[m]["click"] for m in mins)
        ms = sum(by_min[m]["scroll"] for m in mins)
        resp = kb + mc + ms
        if engaged < 3 and resp < 40:
            continue
        app_resp: Counter[str] = Counter()
        app_kb: Counter[str] = Counter()
        for m in mins:
            app_resp.update(by_min[m]["apps"])
            app_kb.update(by_min[m]["app_kb"])
        dom_app = app_resp.most_common(1)[0][0] if app_resp else ""
        kb_density = round(kb / max(1, engaged), 1)
        band = classify_density_band(kb_density)
        kb_share = kb / max(1, resp)
        scroll_share = ms / max(1, resp)
        click_share = mc / max(1, resp)

        # 统计该波次内的应用切换次数
        lo_s, hi_s = start_m * 60.0, (end_m + 1) * 60.0
        wave_fg = [seg[0] for seg in fg_seq if seg[2] > lo_s and seg[1] < hi_s]
        wave_switches = sum(1 for a, b in zip(wave_fg, wave_fg[1:]) if a != b)

        mode = _classify_app_role(kb_share, click_share, scroll_share, kb_density, engaged)
        if wave_switches >= max(15, engaged * 0.8) and kb_share >= 0.25:
            mode = "高频切换协作"

        waves_out.append({
            "start": _hhmm(start_m),
            "end": _hhmm(min(1439, end_m + 1)),
            "start_minute": start_m,
            "end_minute": end_m + 1,
            "span_minutes": (end_m - start_m) + 1,
            "engaged_minutes": engaged,
            "keyboard": kb,
            "clicks": mc,
            "scrolls": ms,
            "responses": resp,
            "kb_density": kb_density,
            "state_band": band,
            "state_label": STATE_BAND_LABELS[band],
            "channel_mode": mode,
            "dominant_app": dom_app,
            "dominant_app_name": _display_name(db, dom_app, hidden_set, alias_map, labels),
            "top_apps": [
                {
                    "app": a,
                    "name": _display_name(db, a, hidden_set, alias_map, labels),
                    "responses": int(c),
                    "share_pct": round(c / max(1, resp) * 100),
                }
                for a, c in app_resp.most_common(3)
            ],
            "switches": wave_switches,
        })
    return waves_out


def rank_salient_signals(profile: dict[str, Any], scope: str = "day") -> list[dict[str, Any]]:
    """L2 显著性筛选器：按强度、偏离度、结构反差排序，只精选 Top 4 最有解释力的强信号。"""
    candidates: list[dict[str, Any]] = []

    if scope == "day":
        tl = profile.get("time_layers") or {}
        base = profile.get("baseline_reading") or {}
        rung = base.get("day_rung") or {}
        comp = profile.get("personal_comparison") or {}
        waves = profile.get("work_waves") or []
        apps = profile.get("app_fingerprints") or []
        wf = profile.get("workflow") or {}

        # 1. 绝对正常线档位（高强度 / 疯魔 / 休整）
        rung_id = rung.get("id")
        kb = int(rung.get("keyboard") or 0)
        if rung_id in {"frenzy", "elite"}:
            score = 92 if rung_id == "frenzy" else 80
            candidates.append({
                "signal_id": "absolute_rung",
                "kind": "baseline_peak",
                "score": score,
                "headline": f"绝对强度落在「{rung['label']}」（键盘 {kb:,} 次，密集档占比 {base.get('dense_share_pct', 0)}%）",
                "evidence": {
                    "day_rung": rung,
                    "dense_minutes": base.get("dense_minutes", 0),
                    "dense_share_pct": base.get("dense_share_pct", 0),
                },
            })
        elif rung_id == "rest" and tl.get("engaged_minutes", 0) >= 15:
            candidates.append({
                "signal_id": "absolute_rung",
                "kind": "baseline_rest",
                "score": 68,
                "headline": f"今天属于「{rung['label']}」（键盘 {kb:,} 次，有效输入 {tl.get('engaged_minutes', 0)} 分钟）",
                "evidence": {"day_rung": rung, "engaged_minutes": tl.get("engaged_minutes", 0)},
            })

        # 2. 28日个人偏离 + 总量 = 时长 × 密度分解
        decomp = comp.get("decomposition") or {}
        vf = decomp.get("volume_factor")
        mf = decomp.get("minutes_factor")
        df = decomp.get("density_factor")
        if vf is not None and (vf >= 1.22 or vf <= 0.78):
            delta = abs(vf - 1.0)
            score = min(90, int(55 + delta * 55))
            direction = "高于" if vf > 1.0 else "低于"
            driver = decomp.get("primary_driver", "")
            candidates.append({
                "signal_id": "volume_decomposition",
                "kind": "personal_deviation",
                "score": score,
                "headline": f"键盘总量是近期 28 日中位的 {vf:.2f} 倍（{direction}常态），{driver}",
                "evidence": decomp,
            })

        # 3. 最长 / 最密连续工作波次
        if waves:
            best_wave = max(waves, key=lambda w: (w["keyboard"] * 0.6 + w["engaged_minutes"] * 35))
            if best_wave["engaged_minutes"] >= 20 or best_wave["keyboard"] >= 1500:
                score = min(88, int(48 + best_wave["engaged_minutes"] * 0.4 + best_wave["kb_density"] * 0.22))
                candidates.append({
                    "signal_id": "hero_work_wave",
                    "kind": "work_wave",
                    "score": score,
                    "headline": (
                        f"主波次 {best_wave['start']}–{best_wave['end']} 持续 {best_wave['span_minutes']} 分钟"
                        f"（有效输入 {best_wave['engaged_minutes']} 分钟，{best_wave['dominant_app_name']} 主导，"
                        f"密度 {best_wave['kb_density']} 键/分·{best_wave['state_label']}）"
                    ),
                    "evidence": best_wave,
                })

        # 4. 通道反差（产出主力 vs 浏览查阅）
        creators = [a for a in apps if a.get("role") == "产出主力" and a.get("engaged_minutes", 0) >= 15]
        browsers = [a for a in apps if a.get("role") == "浏览查阅" and a.get("engaged_minutes", 0) >= 15]
        if creators and browsers:
            c0, b0 = creators[0], browsers[0]
            candidates.append({
                "signal_id": "channel_contrast",
                "kind": "tool_contrast",
                "score": 74,
                "headline": (
                    f"手势明显分化：{c0['display_name']} 是产出主力（{c0['keyboard']:,} 键，密度 {c0['kb_density']} 键/分），"
                    f"而 {b0['display_name']} 偏浏览查阅（滚轮+点击占 {round(b0['scroll_share_pct'] + b0['click_share_pct'])}%，有效 {b0['engaged_minutes']} 分钟）"
                ),
                "evidence": {"creator": c0, "browser": b0},
            })

        # 5. 主干切换回路 A ↔ B
        top_loops = wf.get("top_loops") or []
        if top_loops and top_loops[0]["count"] >= 10:
            lp = top_loops[0]
            score = min(82, int(45 + lp["count"] * 0.9))
            candidates.append({
                "signal_id": "workflow_loop",
                "kind": "workflow_loop",
                "score": score,
                "headline": (
                    f"高频往返回路：{lp['origin_name']} ↔ {lp['hub_name']} 往返 {lp['count']} 次，"
                    f"每次切出中位停留 {lp['median_hub_seconds']} 秒"
                ),
                "evidence": lp,
            })

        # 6. 静默驻留 / 离席挂机剔除提示（区分“窗口开着”与“真正在场”）
        silent_m = float(tl.get("silent_dwell_minutes") or 0)
        wall_m = float(tl.get("wall_foreground_minutes") or 0)
        if silent_m >= 60 and wall_m > 0 and (silent_m / wall_m) >= 0.22:
            candidates.append({
                "signal_id": "silent_dwell_split",
                "kind": "presence_clarity",
                "score": 66,
                "headline": (
                    f"前台驻留 {round(wall_m)} 分钟中约 {round(silent_m)} 分钟属静默挂机/离席，"
                    f"真实在场约 {round(tl.get('present_minutes', 0))} 分钟、有效输入 {tl.get('engaged_minutes', 0)} 分钟"
                ),
                "evidence": tl,
            })

        # 7. 深夜续班 / 长跨度
        span = tl.get("active_span") or {}
        late_m = int(span.get("late_night_minutes") or 0)
        if late_m >= 25:
            candidates.append({
                "signal_id": "late_night_shift",
                "kind": "clock_rhythm",
                "score": min(78, 52 + late_m // 3),
                "headline": f"凌晨 00:00–05:00 有 {late_m} 分钟有效输入（全天首末跨度 {span.get('first_input')}–{span.get('last_input')}）",
                "evidence": span,
            })
    else:
        # 周级显著性筛选
        rungs = profile.get("day_rungs") or {}
        comp = profile.get("personal_comparison") or {}
        mover = profile.get("tool_share_top_mover")
        loops = (profile.get("workflow") or {}).get("top_loops") or []
        clock = profile.get("clock_profile") or {}
        peak_day = profile.get("peak_day")
        valley_day = profile.get("valley_day")

        frenzy_n = len((rungs.get("frenzy") or {}).get("dates") or [])
        elite_n = len((rungs.get("elite") or {}).get("dates") or [])
        if frenzy_n or elite_n >= 2:
            candidates.append({
                "signal_id": "week_rungs",
                "kind": "baseline_peak",
                "score": 90 if frenzy_n else 80,
                "headline": (
                    f"本周出现 {frenzy_n} 天极高强度（≥2.5 万键）与 {elite_n} 天高强度（1.5–2.5 万键），"
                    f"密集状态时间占比 {profile.get('dense_share_pct', 0)}%"
                ),
                "evidence": {"day_rungs": rungs, "dense_share_pct": profile.get("dense_share_pct", 0)},
            })

        decomp = comp.get("decomposition") or {}
        vf = decomp.get("volume_factor")
        if vf is not None and (vf >= 1.18 or vf <= 0.82):
            candidates.append({
                "signal_id": "week_volume_decomp",
                "kind": "personal_deviation",
                "score": min(88, int(55 + abs(vf - 1.0) * 60)),
                "headline": f"本周日均键盘量是前 28 日中位的 {vf:.2f} 倍，{decomp.get('primary_driver', '')}",
                "evidence": decomp,
            })

        if mover:
            candidates.append({
                "signal_id": "tool_share_shift",
                "kind": "tool_shift",
                "score": min(86, int(56 + abs(mover["delta_pct"]) * 1.4)),
                "headline": (
                    f"重心迁移：{mover['display_name']} 键盘份额从 {mover['reference_share_pct']}% "
                    f"变化到 {mover['current_share_pct']}%（{mover['delta_pct']:+.1f} 个百分点）"
                ),
                "evidence": mover,
            })

        if peak_day and valley_day and peak_day["keyboard"] >= max(3000, valley_day["keyboard"] * 1.8):
            factor = round(peak_day["keyboard"] / max(1, valley_day["keyboard"]), 1)
            candidates.append({
                "signal_id": "week_peak_valley",
                "kind": "daily_variation",
                "score": 76,
                "headline": (
                    f"周内起伏拉大：{peak_day['date']}（{peak_day['keyboard']:,} 键）"
                    f"约为 {valley_day['date']}（{valley_day['keyboard']:,} 键）的 {factor} 倍"
                ),
                "evidence": {"peak_day": peak_day, "valley_day": valley_day, "factor": factor},
            })

        if loops and loops[0]["count"] >= 25:
            lp = loops[0]
            candidates.append({
                "signal_id": "week_workflow_loop",
                "kind": "workflow_loop",
                "score": min(82, int(50 + lp["count"] * 0.2)),
                "headline": f"本周主干回路：{lp['origin_name']} ↔ {lp['hub_name']} 往返 {lp['count']} 次（中位停留 {lp['median_hub_seconds']}s）",
                "evidence": lp,
            })

        golden = clock.get("golden_hours") or []
        if golden:
            top_h = golden[0]
            candidates.append({
                "signal_id": "week_golden_hour",
                "kind": "clock_rhythm",
                "score": 70,
                "headline": f"黄金小时集中在 {top_h['hour']:02d}:00（本周累计 {top_h['keyboard_minutes']} 分钟键盘输入，{top_h['days_present']} 天在场）",
                "evidence": {"golden_hours": golden[:3]},
            })

    candidates.sort(key=lambda item: (-item["score"], item["signal_id"]))
    return [c for c in candidates if c["score"] >= 35][:4]


def build_day_rhythm_profile(db, date_str: str, hidden_apps=()) -> dict[str, Any]:
    """L1 + L2 单日完整节律特征包（四层时长 + 波次 + 通道指纹 + 回路 + 28日分解 + 显著信号）。"""
    hidden_set = _normalize_hidden(hidden_apps)
    alias_map: dict[str, str] = {}
    labels = db.app_label_map()

    minute_buckets = _load_day_minute_buckets(db, date_str)
    fg_seq = _load_day_foreground(db, date_str)

    # 1. 四层时长计算
    wall_ranges = _merge_ranges([(s, e) for _, s, e in fg_seq])
    wall_sec = sum(e - s for s, e in wall_ranges)

    engaged_min_set = {m for m, _, kb, mc, ms in minute_buckets if kb + mc + ms > 0}
    kb_min_set = {m for m, _, kb, _, _ in minute_buckets if kb > 0}
    active_buf_ranges = _merge_ranges([
        (m * 60.0, min(86400.0, (m + 1) * 60.0 + PRESENT_TAIL_BUFFER_SECONDS))
        for m in engaged_min_set
    ])
    present_sec = _intersect_length(wall_ranges, active_buf_ranges) if wall_ranges else len(engaged_min_set) * 60.0
    if wall_sec > 0:
        present_sec = min(present_sec, wall_sec)
    # 数学不变量：只要该分钟有真实输入，人就在场，因此 在场时长 >= 有效输入分钟
    present_sec = max(present_sec, len(engaged_min_set) * 60.0)
    wall_min = round(wall_sec / 60.0, 1)
    present_min = round(present_sec / 60.0, 1)
    engaged_min = len(engaged_min_set)
    kb_min = len(kb_min_set)
    silent_dwell_min = round(max(0.0, wall_min - present_min), 1)

    late_night_min = sum(1 for m in engaged_min_set if m < 300)
    if engaged_min_set:
        first_m, last_m = min(engaged_min_set), max(engaged_min_set)
        active_span = {
            "first_input": _hhmm(first_m),
            "last_input": _hhmm(last_m),
            "span_minutes": (last_m - first_m) + 1,
            "late_night_minutes": late_night_min,
        }
    else:
        active_span = {"first_input": None, "last_input": None, "span_minutes": 0, "late_night_minutes": 0}

    total_kb = sum(kb for _, _, kb, _, _ in minute_buckets)
    total_click = sum(mc for _, _, _, mc, _ in minute_buckets)
    total_scroll = sum(ms for _, _, _, _, ms in minute_buckets)
    total_resp = total_kb + total_click + total_scroll
    mean_kb_density = round(total_kb / max(1, engaged_min), 1) if engaged_min else 0.0

    # 2. 15分钟状态谱 & 绝对线
    state_bands = _compute_state_bands_15m(minute_buckets)
    day_rung = classify_day_rung(total_kb)
    baseline_reading = {
        "day_rung": day_rung,
        "mean_kb_density": mean_kb_density,
        "qualified_minutes": state_bands["qualified_minutes"],
        "dense_minutes": state_bands["dense_minutes"],
        "dense_share_pct": state_bands["dense_share_pct"],
        "bands": state_bands["bands"],
    }

    # 3. 连续工作波次
    waves = _segment_work_waves(minute_buckets, fg_seq, db, hidden_set, alias_map, labels)

    # 4. 单应用通道指纹（含在场时长 vs 窗口驻留）
    app_fg_ranges: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for proc, s, e in fg_seq:
        app_fg_ranges[proc].append((s, e))
    app_buckets: dict[str, dict[str, Any]] = defaultdict(lambda: {"kb": 0, "click": 0, "scroll": 0, "mins": set()})
    for m, proc, kb, mc, ms in minute_buckets:
        entry = app_buckets[proc]
        entry["kb"] += kb
        entry["click"] += mc
        entry["scroll"] += ms
        entry["mins"].add(m)

    app_fingerprints = []
    for proc in set(app_fg_ranges) | set(app_buckets):
        if not proc or proc.lower() in _LOCK_PROCESSES:
            continue
        b_info = app_buckets.get(proc)
        kb = int(b_info["kb"]) if b_info else 0
        mc = int(b_info["click"]) if b_info else 0
        ms = int(b_info["scroll"]) if b_info else 0
        resp = kb + mc + ms
        eng_m = len(b_info["mins"]) if b_info else 0
        merged_fg = _merge_ranges(app_fg_ranges.get(proc, []))
        w_sec = sum(e - s for s, e in merged_fg)
        if b_info and b_info["mins"]:
            a_buf = _merge_ranges([(m * 60.0, min(86400.0, (m + 1) * 60.0 + PRESENT_TAIL_BUFFER_SECONDS)) for m in b_info["mins"]])
            p_sec = _intersect_length(merged_fg, a_buf) if merged_fg else eng_m * 60.0
            if w_sec > 0:
                p_sec = min(p_sec, w_sec)
            p_sec = max(p_sec, eng_m * 60.0)
        else:
            p_sec = 0.0
        if resp == 0 and w_sec < 60:
            continue
        kb_share = kb / max(1, resp)
        click_share = mc / max(1, resp)
        scroll_share = ms / max(1, resp)
        kb_dens = round(kb / max(1, eng_m), 1) if eng_m else 0.0
        app_fingerprints.append({
            "app": proc,
            "display_name": _display_name(db, proc, hidden_set, alias_map, labels),
            "user_label": str(labels.get(proc) or ""),
            "wall_minutes": round(w_sec / 60.0, 1),
            "present_minutes": round(p_sec / 60.0, 1),
            "engaged_minutes": eng_m,
            "keyboard": kb,
            "clicks": mc,
            "scrolls": ms,
            "responses": resp,
            "response_share_pct": round(resp / max(1, total_resp) * 100, 1) if total_resp else 0.0,
            "kb_share_pct": round(kb_share * 100, 1),
            "click_share_pct": round(click_share * 100, 1),
            "scroll_share_pct": round(scroll_share * 100, 1),
            "kb_density": kb_dens,
            "role": _classify_app_role(kb_share, click_share, scroll_share, kb_dens, eng_m),
        })
    app_fingerprints.sort(key=lambda a: (-a["responses"], -a["present_minutes"], a["app"]))

    # 5. 切换与回路
    workflow = _extract_workflow_loops(fg_seq, db, hidden_set, alias_map, labels, top_n=5)
    workflow["switches_per_engaged_hour"] = (
        round(workflow["total_switches"] / (engaged_min / 60.0), 1) if engaged_min >= 5 else 0.0
    )

    # 6. 28日个人参照 + 恒等分解
    ref28 = _personal_reference_28d(db, date_str, 28)
    overall = ref28["overall"]
    decomp = {}
    if overall.get("n_days", 0) >= 3 and overall.get("keyboard_median", 0) > 0 and engaged_min >= 5:
        vf = round(total_kb / overall["keyboard_median"], 2)
        mf = round(engaged_min / max(1.0, overall["engaged_minutes_median"]), 2)
        df = round(mean_kb_density / max(0.1, overall["kb_density_median"]), 2)
        if abs(mf - 1.0) >= abs(df - 1.0) * 1.35:
            driver = f"主要由有效输入时长变化驱动（时长因子 {mf:.2f}×，密度因子 {df:.2f}×）"
        elif abs(df - 1.0) >= abs(mf - 1.0) * 1.35:
            driver = f"主要由单位分钟敲击密度变化驱动（密度因子 {df:.2f}×，时长因子 {mf:.2f}×）"
        else:
            driver = f"时长与敲击密度共同推动（时长因子 {mf:.2f}×，密度因子 {df:.2f}×）"
        decomp = {
            "volume_factor": vf,
            "minutes_factor": mf,
            "density_factor": df,
            "reference_keyboard_median": overall["keyboard_median"],
            "reference_engaged_minutes_median": overall["engaged_minutes_median"],
            "reference_kb_density_median": overall["kb_density_median"],
            "primary_driver": driver,
        }

    personal_comparison = {
        "stage": ref28["stage"],
        "target_group": ref28["target_group"],
        "overall": overall,
        "same_calendar_group": ref28["same_calendar_group"],
        "decomposition": decomp,
    }

    profile = {
        "date": date_str,
        "counts": {
            "keyboard": total_kb,
            "clicks": total_click,
            "scrolls": total_scroll,
            "responses": total_resp,
        },
        "time_layers": {
            "wall_foreground_minutes": wall_min,
            "present_minutes": present_min,
            "engaged_minutes": engaged_min,
            "keyboard_minutes": kb_min,
            "silent_dwell_minutes": silent_dwell_min,
            "engagement_ratio": round(engaged_min / max(1.0, present_min), 2) if present_min else 0.0,
            "active_span": active_span,
        },
        "baseline_reading": baseline_reading,
        "work_waves": waves[:12],
        "wave_count": len(waves),
        "app_fingerprints": app_fingerprints[:8],
        "workflow": workflow,
        "personal_comparison": personal_comparison,
    }
    profile["salient_signals"] = rank_salient_signals(profile, scope="day")
    return profile


def build_week_rhythm_profile(db, end_date: str, days: int = 7, hidden_apps=()) -> dict[str, Any]:
    """L1 + L2 周级完整节律特征包（日谱 + 绝对线五档 + 工具迁移 + 黄金小时 + 28日参照 + 强信号）。"""
    hidden_set = _normalize_hidden(hidden_apps)
    alias_map: dict[str, str] = {}
    labels = db.app_label_map()

    day_count = max(1, min(int(days or 7), 31))
    end_dt = datetime.strptime(end_date, "%Y-%m-%d")
    dates = [(end_dt - timedelta(days=offset)).strftime("%Y-%m-%d") for offset in range(day_count - 1, -1, -1)]
    start_date = dates[0]

    daily_rows = []
    hour_kb_mins = Counter()
    hour_days_present: dict[int, set[str]] = defaultdict(set)
    app_week_kb: Counter[str] = Counter()
    app_week_click: Counter[str] = Counter()
    app_week_scroll: Counter[str] = Counter()
    app_week_mins: Counter[str] = Counter()
    app_week_present: Counter[str] = Counter()
    all_loops_count: Counter[tuple[str, str]] = Counter()
    all_loops_dwell: dict[tuple[str, str], list[float]] = defaultdict(list)
    total_switches = 0
    rungs_by_id: dict[str, list[str]] = defaultdict(list)
    total_dense_mins = 0
    total_qual_mins = 0
    late_night_days = 0
    first_inputs = []
    last_inputs = []

    for d in dates:
        mb = _load_day_minute_buckets(db, d)
        fg = _load_day_foreground(db, d)
        wall_ranges = _merge_ranges([(s, e) for _, s, e in fg])
        wall_sec = sum(e - s for s, e in wall_ranges)
        eng_mins = {m for m, _, kb, mc, ms in mb if kb + mc + ms > 0}
        kb_mins = {m for m, _, kb, _, _ in mb if kb > 0}
        buf_ranges = _merge_ranges([(m * 60.0, min(86400.0, (m + 1) * 60.0 + PRESENT_TAIL_BUFFER_SECONDS)) for m in eng_mins])
        present_sec = _intersect_length(wall_ranges, buf_ranges) if wall_ranges else len(eng_mins) * 60.0
        if wall_sec > 0:
            present_sec = min(present_sec, wall_sec)
        present_sec = max(present_sec, len(eng_mins) * 60.0)

        kb = sum(x[2] for x in mb)
        mc = sum(x[3] for x in mb)
        ms = sum(x[4] for x in mb)
        rung = classify_day_rung(kb)
        if eng_mins:
            rungs_by_id[rung["id"]].append(d)
            first_inputs.append(min(eng_mins))
            last_inputs.append(max(eng_mins))
            if sum(1 for m in eng_mins if m < 300) >= 15:
                late_night_days += 1

        sb = _compute_state_bands_15m(mb)
        total_dense_mins += sb["dense_minutes"]
        total_qual_mins += sb["qualified_minutes"]

        for m in kb_mins:
            h = m // 60
            hour_kb_mins[h] += 1
            hour_days_present[h].add(d)

        day_app_mins: dict[str, set[int]] = defaultdict(set)
        for m, proc, k, c, s in mb:
            app_week_kb[proc] += k
            app_week_click[proc] += c
            app_week_scroll[proc] += s
            day_app_mins[proc].add(m)
        for proc, mset in day_app_mins.items():
            app_week_mins[proc] += len(mset)
            app_week_present[proc] += len(mset)

        wf = _extract_workflow_loops(fg, db, hidden_set, alias_map, labels, top_n=8)
        total_switches += wf["total_switches"]
        for lp in wf["top_loops"]:
            key = (lp["origin"], lp["hub"])
            all_loops_count[key] += lp["count"]
            all_loops_dwell[key].append(lp["median_hub_seconds"])

        daily_rows.append({
            "date": d,
            "weekday": datetime.strptime(d, "%Y-%m-%d").strftime("%a"),
            "wall_minutes": round(wall_sec / 60.0, 1),
            "present_minutes": round(present_sec / 60.0, 1),
            "engaged_minutes": len(eng_mins),
            "keyboard_minutes": len(kb_mins),
            "keyboard": kb,
            "clicks": mc,
            "scrolls": ms,
            "responses": kb + mc + ms,
            "kb_density": round(kb / max(1, len(eng_mins)), 1) if eng_mins else 0.0,
            "day_rung": rung["id"],
            "day_rung_label": rung["label"],
        })

    observed = [r for r in daily_rows if r["engaged_minutes"] > 0]
    total_kb = sum(r["keyboard"] for r in daily_rows)
    total_eng = sum(r["engaged_minutes"] for r in daily_rows)
    total_present = round(sum(r["present_minutes"] for r in daily_rows), 1)
    total_wall = round(sum(r["wall_minutes"] for r in daily_rows), 1)
    avg_kb = round(total_kb / max(1, len(observed)))
    avg_eng = round(total_eng / max(1, len(observed)), 1)
    avg_density = round(total_kb / max(1, total_eng), 1) if total_eng else 0.0

    # 与前 28 日的个人参照与工具份额迁移
    ref28 = _personal_reference_28d(db, start_date, 28)
    overall = ref28["overall"]
    decomp = {}
    if overall.get("n_days", 0) >= 5 and overall.get("keyboard_median", 0) > 0 and observed:
        vf = round(avg_kb / overall["keyboard_median"], 2)
        mf = round(avg_eng / max(1.0, overall["engaged_minutes_median"]), 2)
        df = round(avg_density / max(0.1, overall["kb_density_median"]), 2)
        if abs(mf - 1.0) >= abs(df - 1.0) * 1.35:
            driver = f"主要由日均有效输入时长变化驱动（时长因子 {mf:.2f}×，密度因子 {df:.2f}×）"
        elif abs(df - 1.0) >= abs(mf - 1.0) * 1.35:
            driver = f"主要由平均敲击密度变化驱动（密度因子 {df:.2f}×，时长因子 {mf:.2f}×）"
        else:
            driver = f"时长与密度同步变化（时长因子 {mf:.2f}×，密度因子 {df:.2f}×）"
        decomp = {
            "volume_factor": vf,
            "minutes_factor": mf,
            "density_factor": df,
            "reference_keyboard_median": overall["keyboard_median"],
            "reference_engaged_minutes_median": overall["engaged_minutes_median"],
            "reference_kb_density_median": overall["kb_density_median"],
            "primary_driver": driver,
        }

    # 28日参照工具键盘份额，找出份额跃迁最大的主力工具
    ref_lo = (datetime.strptime(start_date, "%Y-%m-%d") - timedelta(days=28)).strftime("%Y-%m-%dT00:00:00")
    ref_hi = f"{start_date}T00:00:00"
    ref_app_rows = db._conn.execute(
        "SELECT process_name, SUM(keyboard_down_count) FROM interaction_buckets "
        f"WHERE started_at >= ? AND started_at < ? AND LOWER(process_name) NOT IN {_LOCK_PROCESSES_SQL} "
        "GROUP BY process_name",
        (ref_lo, ref_hi),
    ).fetchall()
    ref_kb_by_app = {str(p or ""): int(k or 0) for p, k in ref_app_rows if int(k or 0) > 0}
    ref_kb_total = sum(ref_kb_by_app.values())
    mover = None
    if ref_kb_total > 0 and total_kb > 0:
        best_abs = 0.0
        for proc in set(ref_kb_by_app) | set(app_week_kb):
            if not proc or proc.lower() in _LOCK_PROCESSES:
                continue
            cur_s = app_week_kb.get(proc, 0) / total_kb * 100.0
            ref_s = ref_kb_by_app.get(proc, 0) / ref_kb_total * 100.0
            delta = cur_s - ref_s
            if abs(delta) >= 6.0 and max(cur_s, ref_s) >= 8.0 and abs(delta) > best_abs:
                best_abs = abs(delta)
                mover = {
                    "app": proc,
                    "display_name": _display_name(db, proc, hidden_set, alias_map, labels),
                    "reference_share_pct": round(ref_s, 1),
                    "current_share_pct": round(cur_s, 1),
                    "delta_pct": round(delta, 1),
                }

    app_fingerprints = []
    for proc in set(app_week_kb) | set(app_week_click) | set(app_week_scroll):
        if not proc or proc.lower() in _LOCK_PROCESSES:
            continue
        kb = app_week_kb[proc]
        mc = app_week_click[proc]
        ms = app_week_scroll[proc]
        resp = kb + mc + ms
        eng_m = app_week_mins[proc]
        if resp <= 0:
            continue
        kb_s = kb / resp
        mc_s = mc / resp
        ms_s = ms / resp
        kd = round(kb / max(1, eng_m), 1)
        app_fingerprints.append({
            "app": proc,
            "display_name": _display_name(db, proc, hidden_set, alias_map, labels),
            "user_label": str(labels.get(proc) or ""),
            "engaged_minutes": eng_m,
            "keyboard": kb,
            "clicks": mc,
            "scrolls": ms,
            "responses": resp,
            "kb_share_of_week_pct": round(kb / max(1, total_kb) * 100, 1) if total_kb else 0.0,
            "kb_density": kd,
            "role": _classify_app_role(kb_s, mc_s, ms_s, kd, eng_m),
        })
    app_fingerprints.sort(key=lambda a: (-a["responses"], a["app"]))

    golden_hours = [
        {
            "hour": h,
            "keyboard_minutes": int(mins),
            "days_present": len(hour_days_present[h]),
        }
        for h, mins in hour_kb_mins.most_common(4)
        if mins >= 20
    ]

    top_loops = [
        {
            "origin": orig,
            "origin_name": _display_name(db, orig, hidden_set, alias_map, labels),
            "hub": hub,
            "hub_name": _display_name(db, hub, hidden_set, alias_map, labels),
            "count": int(cnt),
            "median_hub_seconds": round(statistics.median(all_loops_dwell[(orig, hub)]), 1),
        }
        for (orig, hub), cnt in all_loops_count.most_common(5)
    ]

    peak_day = max(observed, key=lambda r: r["keyboard"]) if observed else None
    valley_day = min(observed, key=lambda r: r["keyboard"]) if len(observed) >= 2 else None
    day_rungs_summary = {
        rid: {"label": DAY_RUNG_LABELS[rid], "days": len(ds), "dates": ds}
        for rid, ds in rungs_by_id.items()
    }

    profile = {
        "range": {"start": start_date, "end": end_date, "days": day_count},
        "observed_days": len(observed),
        "totals": {
            "keyboard": total_kb,
            "clicks": sum(r["clicks"] for r in daily_rows),
            "scrolls": sum(r["scrolls"] for r in daily_rows),
            "responses": sum(r["responses"] for r in daily_rows),
            "wall_foreground_minutes": total_wall,
            "present_minutes": total_present,
            "engaged_minutes": total_eng,
            "silent_dwell_minutes": round(max(0.0, total_wall - total_present), 1),
            "avg_daily_keyboard": avg_kb,
            "avg_daily_engaged_minutes": avg_eng,
            "mean_kb_density": avg_density,
        },
        "dense_minutes": total_dense_mins,
        "dense_share_pct": round(total_dense_mins / max(1, total_qual_mins) * 100, 1) if total_qual_mins else 0.0,
        "day_rungs": day_rungs_summary,
        "peak_day": peak_day,
        "valley_day": valley_day,
        "daily": daily_rows,
        "app_fingerprints": app_fingerprints[:8],
        "tool_share_top_mover": mover,
        "workflow": {"total_switches": total_switches, "top_loops": top_loops},
        "clock_profile": {
            "median_first_input": _hhmm(round(statistics.median(first_inputs))) if first_inputs else None,
            "median_last_input": _hhmm(round(statistics.median(last_inputs))) if last_inputs else None,
            "late_night_days": late_night_days,
            "golden_hours": golden_hours,
        },
        "personal_comparison": {
            "stage": ref28["stage"],
            "overall": overall,
            "decomposition": decomp,
        },
    }
    profile["salient_signals"] = rank_salient_signals(profile, scope="week")
    return profile


# ── L3 Agent 只读本地下钻工具（零隐私泄露，低延迟） ────────────────────────


def _parse_hhmm_minute(value: str, default: int) -> int:
    try:
        parts = str(value or "").strip().split(":")
        return max(0, min(1440, int(parts[0]) * 60 + int(parts[1])))
    except Exception:
        return default


def tool_get_wave_detail(db, date_str: str, start_hhmm: str, end_hhmm: str, hidden_apps=()) -> dict[str, Any]:
    """下钻查看指定日期 [start_hhmm, end_hhmm] 波次内的应用构成、5 分钟强度切片与切换。"""
    hidden_set = _normalize_hidden(hidden_apps)
    alias_map: dict[str, str] = {}
    labels = db.app_label_map()

    s_min = _parse_hhmm_minute(start_hhmm, 0)
    e_min = _parse_hhmm_minute(end_hhmm, 1440)
    if e_min <= s_min:
        e_min = min(1440, s_min + 60)

    mb = [row for row in _load_day_minute_buckets(db, date_str) if s_min <= row[0] < e_min]
    fg = [seg for seg in _load_day_foreground(db, date_str) if seg[2] > s_min * 60.0 and seg[1] < e_min * 60.0]

    slices: dict[int, dict[str, Any]] = {}
    app_totals: dict[str, dict[str, Any]] = defaultdict(lambda: {"kb": 0, "click": 0, "scroll": 0, "mins": set()})
    for m, proc, kb, mc, ms in mb:
        slot_m = (m // 5) * 5
        sl = slices.setdefault(slot_m, {"start": _hhmm(slot_m), "kb": 0, "click": 0, "scroll": 0, "apps": Counter()})
        sl["kb"] += kb
        sl["click"] += mc
        sl["scroll"] += ms
        sl["apps"][proc] += kb + mc + ms

        ap = app_totals[proc]
        ap["kb"] += kb
        ap["click"] += mc
        ap["scroll"] += ms
        ap["mins"].add(m)

    timeline = []
    for slot_m in sorted(slices):
        sl = slices[slot_m]
        dom = sl["apps"].most_common(1)[0][0] if sl["apps"] else ""
        timeline.append({
            "time": sl["start"],
            "keyboard": sl["kb"],
            "clicks": sl["click"],
            "scrolls": sl["scroll"],
            "dominant_app": _display_name(db, dom, hidden_set, alias_map, labels),
        })

    apps_summary = []
    for proc, info in sorted(app_totals.items(), key=lambda kv: -(kv[1]["kb"] + kv[1]["click"] + kv[1]["scroll"]))[:6]:
        eng = len(info["mins"])
        resp = info["kb"] + info["click"] + info["scroll"]
        apps_summary.append({
            "app": _display_name(db, proc, hidden_set, alias_map, labels),
            "engaged_minutes": eng,
            "keyboard": info["kb"],
            "clicks": info["click"],
            "scrolls": info["scroll"],
            "kb_density": round(info["kb"] / max(1, eng), 1),
            "role": _classify_app_role(
                info["kb"] / max(1, resp),
                info["click"] / max(1, resp),
                info["scroll"] / max(1, resp),
                info["kb"] / max(1, eng),
                eng,
            ),
        })

    wf = _extract_workflow_loops(fg, db, hidden_set, alias_map, labels, top_n=4)
    masked_loops = [
        {
            "origin": lp["origin_name"],
            "hub": lp["hub_name"],
            "count": lp["count"],
            "median_hub_seconds": lp["median_hub_seconds"],
        }
        for lp in wf["top_loops"]
    ]
    return {
        "date": date_str,
        "time_range": f"{_hhmm(s_min)}-{_hhmm(min(1439, e_min))}",
        "engaged_minutes": len({r[0] for r in mb}),
        "keyboard": sum(r[2] for r in mb),
        "clicks": sum(r[3] for r in mb),
        "scrolls": sum(r[4] for r in mb),
        "apps": apps_summary,
        "switches": wf["total_switches"],
        "top_loops": masked_loops,
        "five_min_slices": timeline[:24],
    }


def tool_get_app_history(db, app_name: str, end_date: str, days: int = 14, hidden_apps=()) -> dict[str, Any]:
    """下钻查看某个应用近 N 天的输入趋势、有效分钟与敲击密度变化。"""
    hidden_set = _normalize_hidden(hidden_apps)
    target = str(app_name or "").strip().lower().removesuffix(".exe")
    if not target or target in hidden_set:
        return {"app": app_name, "error": "应用未找到或已隐藏", "days": []}

    day_count = max(3, min(int(days or 14), 30))
    end_dt = datetime.strptime(end_date, "%Y-%m-%d")
    start_dt = end_dt - timedelta(days=day_count - 1)
    lo = start_dt.strftime("%Y-%m-%dT00:00:00")
    hi = (end_dt + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00")

    rows = db._conn.execute(
        "SELECT substr(started_at, 1, 10) AS d, process_name, "
        "  COUNT(DISTINCT substr(started_at, 1, 16)) AS eng_m, "
        "  SUM(keyboard_down_count), SUM(mouse_button_count), SUM(scroll_event_count) "
        "FROM interaction_buckets "
        "WHERE started_at >= ? AND started_at < ? "
        "AND (LOWER(process_name)=? OR LOWER(process_name)=?) "
        "GROUP BY d, process_name ORDER BY d",
        (lo, hi, target, f"{target}.exe"),
    ).fetchall()

    matched_proc = ""
    daily = []
    for d, proc, eng_m, kb, mc, ms in rows:
        matched_proc = proc
        eng_m = int(eng_m or 0)
        kb, mc, ms = int(kb or 0), int(mc or 0), int(ms or 0)
        daily.append({
            "date": d,
            "engaged_minutes": eng_m,
            "keyboard": kb,
            "clicks": mc,
            "scrolls": ms,
            "kb_density": round(kb / max(1, eng_m), 1) if eng_m else 0.0,
        })
    kbs = [r["keyboard"] for r in daily if r["engaged_minutes"] > 0]
    return {
        "app": matched_proc or app_name,
        "user_label": str(db.app_label_map().get(matched_proc, "")),
        "span_days": day_count,
        "active_days": len(daily),
        "median_keyboard": round(statistics.median(kbs)) if kbs else 0,
        "daily": daily,
    }


def tool_get_period_comparison(db, end_date: str, days: int = 28, hidden_apps=()) -> dict[str, Any]:
    """下钻查看近 28 天工作日/周末分位基线、最高 3 天与最轻 3 天。"""
    ref = _personal_reference_28d(db, end_date, max(7, min(int(days or 28), 60)))
    samples = ref.get("samples") or []
    ordered = sorted(samples, key=lambda s: s["keyboard"], reverse=True)
    return {
        "span_days": ref["span_days"],
        "stage": ref["stage"],
        "overall": ref["overall"],
        "same_calendar_group": ref["same_calendar_group"],
        "top_days": ordered[:3],
        "lightest_days": list(reversed(ordered[-3:])) if len(ordered) >= 3 else ordered,
    }


def tool_get_day_switches(db, date_str: str, top_n: int = 8, hidden_apps=()) -> dict[str, Any]:
    """下钻查看某天的主干切换回路与最长连续单应用停留段。"""
    hidden_set = _normalize_hidden(hidden_apps)
    alias_map: dict[str, str] = {}
    labels = db.app_label_map()
    fg = _load_day_foreground(db, date_str)
    wf = _extract_workflow_loops(fg, db, hidden_set, alias_map, labels, top_n=max(1, min(int(top_n or 8), 12)))

    longest_stretches = sorted(
        (
            {
                "app": _display_name(db, proc, hidden_set, alias_map, labels),
                "start": _hhmm(int(s // 60)),
                "end": _hhmm(min(1439, int(e // 60))),
                "minutes": round((e - s) / 60.0, 1),
            }
            for proc, s, e in fg
            if e - s >= 300.0
        ),
        key=lambda item: -item["minutes"],
    )[:6]
    masked_loops = [
        {
            "origin": lp["origin_name"],
            "hub": lp["hub_name"],
            "count": lp["count"],
            "median_hub_seconds": lp["median_hub_seconds"],
        }
        for lp in wf["top_loops"]
    ]
    return {
        "date": date_str,
        "total_switches": wf["total_switches"],
        "median_dwell_seconds": wf["median_dwell_seconds"],
        "top_loops": masked_loops,
        "longest_single_app_stretches": longest_stretches,
    }


def _select_compact_waves(waves: list[dict[str, Any]], max_items: int = 12) -> list[dict[str, Any]]:
    """在控制 token 的前提下保留全天关键波次（避免按前 6 段截断导致下午/晚间主波次丢失）。"""
    if len(waves) <= max_items:
        return list(waves)
    indexed = list(enumerate(waves))
    ranked = sorted(
        indexed,
        key=lambda item: (
            1 if (int(item[1].get("engaged_minutes") or 0) >= 5 or int(item[1].get("keyboard") or 0) >= 100) else 0,
            int(item[1].get("keyboard") or 0),
            int(item[1].get("engaged_minutes") or 0),
            -item[0],
        ),
        reverse=True,
    )
    chosen_indices = sorted(idx for idx, _ in ranked[:max_items])
    return [waves[idx] for idx in chosen_indices]


def compact_day_profile_for_ai(profile: dict[str, Any]) -> dict[str, Any]:
    """裁剪单日 L1/L2 特征包为高信噪比、低 token 出站结构（零标题/路径/window键）。"""
    if not isinstance(profile, dict) or not profile:
        return {}
    base = profile.get("baseline_reading") or {}
    wf = profile.get("workflow") or {}
    comp = profile.get("personal_comparison") or {}
    waves = [
        {
            "start": w.get("start"),
            "end": w.get("end"),
            "span_minutes": w.get("span_minutes"),
            "engaged_minutes": w.get("engaged_minutes"),
            "keyboard": w.get("keyboard"),
            "kb_density": w.get("kb_density"),
            "state_label": w.get("state_label"),
            "channel_mode": w.get("channel_mode"),
            "dominant_app": w.get("dominant_app_name"),
            "switches": w.get("switches"),
        }
        for w in _select_compact_waves(list(profile.get("work_waves") or []), max_items=12)
    ]
    apps = [
        {
            "name": a.get("display_name"),
            "role": a.get("role"),
            "present_minutes": a.get("present_minutes"),
            "engaged_minutes": a.get("engaged_minutes"),
            "keyboard": a.get("keyboard"),
            "clicks": a.get("clicks"),
            "scrolls": a.get("scrolls"),
            "kb_density": a.get("kb_density"),
            "kb_share_pct": a.get("kb_share_pct"),
            "scroll_share_pct": a.get("scroll_share_pct"),
        }
        for a in (profile.get("app_fingerprints") or [])[:6]
    ]
    loops = [
        {
            "origin": lp.get("origin_name"),
            "hub": lp.get("hub_name"),
            "count": lp.get("count"),
            "median_hub_seconds": lp.get("median_hub_seconds"),
        }
        for lp in (wf.get("top_loops") or [])[:4]
    ]
    signals = [
        {
            "signal_id": s.get("signal_id"),
            "kind": s.get("kind"),
            "score": s.get("score"),
            "headline": s.get("headline"),
        }
        for s in (profile.get("salient_signals") or [])[:4]
    ]
    return {
        "time_layers": profile.get("time_layers") or {},
        "baseline_reading": {
            "day_rung": base.get("day_rung"),
            "mean_kb_density": base.get("mean_kb_density"),
            "dense_minutes": base.get("dense_minutes"),
            "dense_share_pct": base.get("dense_share_pct"),
            "bands": [
                {
                    "label": b.get("label"),
                    "engaged_minutes": b.get("engaged_minutes"),
                    "share_pct": b.get("share_pct"),
                }
                for b in (base.get("bands") or [])[:5]
            ],
        },
        "work_waves": waves,
        "wave_count": int(profile.get("wave_count") or len(waves)),
        "app_fingerprints": apps,
        "workflow": {
            "total_switches": wf.get("total_switches", 0),
            "switches_per_engaged_hour": wf.get("switches_per_engaged_hour", 0.0),
            "median_dwell_seconds": wf.get("median_dwell_seconds"),
            "top_loops": loops,
        },
        "personal_28d": {
            "stage": comp.get("stage"),
            "target_group": comp.get("target_group"),
            "overall": comp.get("overall") or {},
            "decomposition": comp.get("decomposition") or {},
        },
        "salient_signals": signals,
    }


def compact_week_profile_for_ai(profile: dict[str, Any]) -> dict[str, Any]:
    """裁剪周级 L1/L2 特征包为高信噪比、低 token 出站结构。"""
    if not isinstance(profile, dict) or not profile:
        return {}
    wf = profile.get("workflow") or {}
    comp = profile.get("personal_comparison") or {}
    return {
        "range": profile.get("range"),
        "observed_days": profile.get("observed_days"),
        "totals": profile.get("totals"),
        "dense_share_pct": profile.get("dense_share_pct"),
        "day_rungs": profile.get("day_rungs"),
        "peak_day": profile.get("peak_day"),
        "valley_day": profile.get("valley_day"),
        "daily": [
            {
                "date": r.get("date"),
                "weekday": r.get("weekday"),
                "present_minutes": r.get("present_minutes"),
                "engaged_minutes": r.get("engaged_minutes"),
                "keyboard": r.get("keyboard"),
                "kb_density": r.get("kb_density"),
                "day_rung": r.get("day_rung"),
            }
            for r in (profile.get("daily") or [])
        ],
        "app_fingerprints": [
            {
                "name": a.get("display_name"),
                "role": a.get("role"),
                "engaged_minutes": a.get("engaged_minutes"),
                "keyboard": a.get("keyboard"),
                "kb_share_of_week_pct": a.get("kb_share_of_week_pct"),
                "kb_density": a.get("kb_density"),
            }
            for a in (profile.get("app_fingerprints") or [])[:6]
        ],
        "tool_share_top_mover": profile.get("tool_share_top_mover"),
        "workflow": {
            "total_switches": wf.get("total_switches", 0),
            "top_loops": [
                {
                    "origin": lp.get("origin_name"),
                    "hub": lp.get("hub_name"),
                    "count": lp.get("count"),
                    "median_hub_seconds": lp.get("median_hub_seconds"),
                }
                for lp in (wf.get("top_loops") or [])[:4]
            ],
        },
        "clock_profile": profile.get("clock_profile"),
        "personal_28d": {
            "stage": comp.get("stage"),
            "overall": comp.get("overall") or {},
            "decomposition": comp.get("decomposition") or {},
        },
        "salient_signals": [
            {
                "signal_id": s.get("signal_id"),
                "kind": s.get("kind"),
                "score": s.get("score"),
                "headline": s.get("headline"),
            }
            for s in (profile.get("salient_signals") or [])[:4]
        ],
    }
