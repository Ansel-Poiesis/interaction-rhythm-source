"""AI-backed handfeel replay generation."""
import json
import os
import re
import statistics
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

from interaction_rhythm.ai_config import load_ai_config, public_base_url
from interaction_rhythm.rhythm_analytics import (
    build_day_rhythm_profile,
    build_week_rhythm_profile,
    compact_day_profile_for_ai,
    compact_week_profile_for_ai,
    tool_get_app_history,
    tool_get_day_switches,
    tool_get_period_comparison,
    tool_get_wave_detail,
)


DEFAULT_BASE_URL = "https://token-plan-cn.xiaomimimo.com/v1"
DEFAULT_MODEL = "mimo-v2.5-pro"

ALLOWED_CLAIM_IDS = {
    *(f"A{index:02d}" for index in range(1, 10)),
    *(f"Q{index:02d}" for index in range(1, 9)),
    *(f"U{index:02d}" for index in range(1, 4)),
}
FORBIDDEN_CLAIM_IDS = {f"F{index:02d}" for index in range(1, 13)}
FORBIDDEN_OUTPUT_TERMS = (
    "打了多少字",
    "写了多少内容",
    "人格",
    "确诊",
    "诊断为",
    "抑郁症",
    "焦虑症",
    "多动症",
    "超过用户",
    "更了解你的意图",
    "系统比用户更了解",
    "全天数据完整",
    "完全私密",
    "绝不上传",
)
FORBIDDEN_OUTPUT_PATTERNS = (
    re.compile(r"超过(?:了)?\s*\d+(?:\.\d+)?\s*%?\s*(?:的)?\s*用户", re.IGNORECASE),
    re.compile(r"超过(?:了)?\s*其他\s*用户", re.IGNORECASE),
)


def _load_hidden_apps() -> list[str]:
    try:
        from settings import get_settings

        raw = get_settings().get("hidden_apps") or []
        return [str(item) for item in raw if str(item or "").strip()]
    except Exception:
        return []


def _clean_url(base_url: str) -> str:
    base = (base_url or DEFAULT_BASE_URL).strip().rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


def _headers(api_key: str, header_mode: str = "") -> dict:
    header_mode = (header_mode or os.getenv("MIMO_AUTH_HEADER", "")).strip().lower()
    headers = {"Content-Type": "application/json"}
    if header_mode == "api-key":
        headers["api-key"] = api_key
    elif header_mode == "authorization":
        headers["Authorization"] = f"Bearer {api_key}"
    else:
        headers["Authorization"] = f"Bearer {api_key}"
        headers["api-key"] = api_key
    return headers


def _env_first(*names: str) -> str:
    for name in names:
        value = os.getenv(name, "").strip()
        if value:
            return value
    return ""


def _provider_name(provider: str, model: str = "") -> str:
    names = {
        "deepseek": "DeepSeek",
        "openai": "OpenAI 兼容模型",
        "mimo": "MiMo",
    }
    return names.get(provider, provider or "AI")


def _provider_note(provider: str) -> str:
    return f"由{_provider_name(provider)}根据本机聚合活动数据生成，不包含输入内容或窗口正文。"


def _app_name(db, app: str) -> str:
    try:
        return db._app_display_name(app)
    except Exception:
        name = (app or "").strip()
        return name[:-4] if name.lower().endswith(".exe") else name


def _hour_range(hour: int | None) -> str:
    if hour is None:
        return ""
    return f"{hour:02d}:00-{(hour + 1) % 24:02d}:00"


def _segment_density(responses: int, active_seconds: int) -> str:
    """判断一个时段的响应密度等级"""
    if responses == 0:
        return "静默"
    if active_seconds <= 0:
        return "覆盖不足"
    rpm = responses / (active_seconds / 60)
    if rpm >= 8:
        return "密集"
    if rpm >= 3:
        return "稳定"
    return "零星"


def _build_timeline_segments(db, date: str) -> list[dict]:
    """把一天切成6个4小时段，给AI时序感"""
    segments = []
    for start in range(0, 24, 4):
        total_r = 0
        top_app = ""
        top_r = 0
        for h in range(start, start + 4):
            detail = db.hour_detail(date, h)
            total_r += detail.get("responses", 0)
            for app in detail.get("apps", []):
                if app.get("responses", 0) > top_r:
                    top_r = app["responses"]
                    top_app = _app_name(db, app.get("app", ""))
        active_s = sum(
            int((db.hour_detail(date, h).get("coverage") or {}).get("healthy_seconds") or 0)
            for h in range(start, start + 4)
        )
        segments.append({
            "range": f"{start:02d}:00-{(start + 4) % 24:02d}:00",
            "responses": total_r,
            "density": _segment_density(total_r, active_s),
            "top_app": top_app if total_r > 0 else "",
        })
    return segments


def _median(values: list[int]) -> float:
    """计算中位数，空列表返回0"""
    if not values:
        return 0
    return statistics.median(values)


def _active_minutes(db, date: str) -> int:
    """统计有键盘/鼠标响应的分钟数（排除纯前台停留无操作的时间）"""
    try:
        day = datetime.strptime(date, "%Y-%m-%d").date()
        next_day = (day + timedelta(days=1)).isoformat()
    except (TypeError, ValueError):
        return 0
    try:
        # 优先读规范表 interaction_buckets（保持 1 分钟精度且走 idx_bucket_started 范围索引）。
        rows = db._conn.execute(
            "SELECT DISTINCT substr(started_at, 1, 16) FROM interaction_buckets "
            "WHERE started_at >= ? AND started_at < ? "
            "AND (keyboard_down_count > 0 OR mouse_button_count > 0 OR scroll_event_count > 0)",
            (date, next_day),
        ).fetchall()
        if rows:
            return len(rows)
        rows = db._conn.execute(
            "SELECT DISTINCT substr(ts, 1, 16) FROM app_interactions "
            "WHERE ts >= ? AND ts < ? AND (keyboard > 0 OR mouse > 0)",
            (date, next_day),
        ).fetchall()
        return len(rows)
    except Exception:
        return 0


def _build_7d_comparison(db, date: str) -> dict:
    """对比今天和过去7天中位数（按有响应的分钟归一化）"""
    try:
        today = db.day_stats(date)
        today_r = int(today.get("keystrokes", 0)) + int(today.get("mouse_events", 0))
    except Exception:
        return {}

    today_mins = _active_minutes(db, date)
    if today_mins < 5:
        return {}

    past_rpm = []
    past_responses = []
    d = datetime.strptime(date, "%Y-%m-%d")
    for i in range(1, 8):
        prev = (d - timedelta(days=i)).strftime("%Y-%m-%d")
        try:
            s = db.day_stats(prev)
            r = int(s.get("keystrokes", 0)) + int(s.get("mouse_events", 0))
            mins = _active_minutes(db, prev)
            if r > 0 and mins >= 5:
                past_responses.append(r)
                past_rpm.append(round(r / mins, 2))
        except Exception:
            pass

    if not past_rpm:
        return {}

    today_rpm = round(today_r / today_mins, 2)
    median_rpm = _median(past_rpm)
    diff_pct = round((today_rpm - median_rpm) / max(0.01, median_rpm) * 100)

    if len(past_rpm) >= 3:
        sorted_rpm = sorted(past_rpm)
        q1 = sorted_rpm[len(sorted_rpm) // 4]
        q3 = sorted_rpm[len(sorted_rpm) * 3 // 4]
        iqr = q3 - q1
        volatility = "波动大" if iqr > median_rpm * 0.5 else "波动小"
    else:
        volatility = "数据少"

    return {
        "today_responses": today_r,
        "today_rpm": today_rpm,
        "today_active_mins": today_mins,
        "median_7d_rpm": round(median_rpm, 2),
        "diff_percent": diff_pct,
        "trend": "比平时更密" if diff_pct > 15 else ("比平时更疏" if diff_pct < -15 else "和平时持平"),
        "volatility": volatility,
        "sample_days": len(past_rpm),
    }


def _compact_day_context(db, date: str) -> dict:
    """组装给AI的完整上下文：当天数据 + 时间分段 + 7天对比"""
    stats = db.day_stats(date)
    apps = db.app_chart(date)
    hourly = db.hourly_chart(date)
    keyboard = int(stats.get("keystrokes") or 0)
    mouse = int(stats.get("mouse_events") or 0)
    split_available = bool(stats.get("mouse_split_available"))
    mouse_buttons = int(stats.get("mouse_button_events") or 0)
    scroll_events = int(stats.get("scroll_events") or 0)
    responses = keyboard + mouse
    peak_hour = max(range(24), key=lambda h: hourly[h]) if responses else None
    top_hours = sorted(
        ({"hour": h, "range": _hour_range(h), "responses": int(v)} for h, v in enumerate(hourly) if v),
        key=lambda item: item["responses"],
        reverse=True,
    )[:5]
    top_apps = []
    for app in apps[:6]:
        top_apps.append({
            "name": _app_name(db, app.get("app", "")),
            "minutes": round(int(app.get("seconds") or 0) / 60),
            "responses": int(app.get("responses") or 0),
            "share": round((app.get("response_share") or 0) * 100),
            "density": app.get("response_density") or 0,
        })

    segments = _build_timeline_segments(db, date)
    comparison = _build_7d_comparison(db, date)

    kb_ratio = round(keyboard / max(1, responses) * 100)
    mouse_ratio = 100 - kb_ratio
    if kb_ratio >= 70:
        input_type = "键盘主导"
    elif mouse_ratio >= 70:
        input_type = "鼠标主导"
    else:
        input_type = "混合输入"

    metric_version = stats.get("metric_version") or "legacy-1.x"
    coverage = stats.get("coverage") or {"status": "insufficient_data", "ratio": None}
    facts = [
        {
            "fact_id": f"{date}:keyboard",
            "metric_id": "IR-EVT-001",
            "metric_version": metric_version,
            "value": keyboard,
            "unit": "event",
        },
        {
            "fact_id": f"{date}:foreground",
            "metric_id": "IR-FG-001",
            "metric_version": metric_version,
            "value": int(stats.get("foreground_seconds") or stats.get("total_seconds") or 0),
            "unit": "second",
        },
    ]
    if split_available:
        facts.extend([
            {
                "fact_id": f"{date}:mouse-buttons",
                "metric_id": "IR-EVT-002",
                "metric_version": metric_version,
                "value": mouse_buttons,
                "unit": "event",
            },
            {
                "fact_id": f"{date}:scroll",
                "metric_id": "IR-EVT-003",
                "metric_version": metric_version,
                "value": scroll_events,
                "unit": "event",
            },
        ])
    else:
        facts.append({
            "fact_id": f"{date}:mouse-legacy",
            "metric_id": "IR-EVT-004",
            "metric_version": metric_version,
            "value": mouse,
            "unit": "event",
            "boundary": "legacy mouse count cannot be split into clicks and scrolls",
        })
    facts.extend([
        {
            "fact_id": f"{date}:hourly-distribution",
            "metric_id": "IR-DER-004",
            "metric_version": metric_version,
            "value": top_hours,
            "unit": "event_by_local_hour",
        },
        {
            "fact_id": f"{date}:coverage",
            "metric_id": "IR-HLT-003",
            "metric_version": metric_version,
            "value": coverage,
            "unit": "ratio",
        },
    ])

    rhythm_profile = None
    if hasattr(db, "_conn"):
        try:
            rhythm_profile = build_day_rhythm_profile(db, date, hidden_apps=_load_hidden_apps())
        except Exception:
            rhythm_profile = None

    result = {
        "date": date,
        "keyboard": keyboard,
        "mouse": mouse,
        "mouse_buttons": mouse_buttons,
        "scroll_events": scroll_events,
        "mouse_split_available": split_available,
        "responses": responses,
        "input_type": input_type,
        "kb_ratio": kb_ratio,
        "foreground_minutes": round(int(stats.get("foreground_seconds") or stats.get("total_seconds") or 0) / 60),
        "peak_hour": peak_hour,
        "peak_range": _hour_range(peak_hour),
        "top_hours": top_hours,
        "top_apps": top_apps,
        "segments": segments,
        "comparison": comparison,
        "metric_version": metric_version,
        "coverage": coverage,
        "facts": facts,
    }
    if rhythm_profile:
        result["rhythm_profile"] = rhythm_profile
    return result


def _extract_json(text: str) -> dict | None:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.I)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, flags=re.S)
        if match:
            try:
                return json.loads(match.group(0))
            except json.JSONDecodeError:
                return None
    return None


CLAIM_METRIC_REQUIREMENTS = {
    "A01": {"IR-EVT-001"},
    "A02": {"IR-EVT-002", "IR-EVT-003"},
    "A03": {"IR-FG-001"},
    "A06": {"IR-HLT-003"},
    "A09": {"IR-HLT-003"},
    "Q02": {"IR-DER-004"},
    "Q08": {"IR-HLT-003", "IR-BAS-001"},
}


def _contains_forbidden_output(text: str) -> bool:
    lowered = str(text or "").casefold()
    if any(term.casefold() in lowered for term in FORBIDDEN_OUTPUT_TERMS):
        return True
    return any(pattern.search(str(text or "")) for pattern in FORBIDDEN_OUTPUT_PATTERNS)


def _validated_response_items(items, context: dict) -> list[dict]:
    """Keep usable model items and discard only the malformed or unsafe item."""
    facts = {
        str(fact.get("fact_id")): fact
        for fact in context.get("facts", [])
        if isinstance(fact, dict) and fact.get("fact_id")
    }
    theories = {
        str(item.get("theory_id")): item
        for item in context.get("research_context", [])
        if isinstance(item, dict) and item.get("theory_id")
    }
    metric_version = str(context.get("metric_version") or "")
    validated = []
    for candidate in items if isinstance(items, list) else []:
        item = candidate if isinstance(candidate, dict) else {"text": candidate}
        raw_text = _clean_text(str(item.get("text") or item.get("finding") or ""))
        if not raw_text or _contains_forbidden_output(raw_text):
            continue

        supplied_fact_ids = item.get("fact_ids") if isinstance(item.get("fact_ids"), list) else []
        fact_ids = [
            str(value).strip()
            for value in supplied_fact_ids
            if str(value).strip() in facts
        ]
        metric_ids = sorted({
            str(facts[fact_id].get("metric_id") or "")
            for fact_id in fact_ids
            if str(facts[fact_id].get("metric_id") or "")
        })
        theory_ids = [
            str(value).strip()
            for value in item.get("theory_ids", [])
            if str(value).strip() in theories
        ] if isinstance(item.get("theory_ids"), list) else []
        claim_id = str(item.get("claim_id") or "INTERPRETATION").strip().upper()
        if claim_id in FORBIDDEN_CLAIM_IDS:
            continue
        confidence = str(item.get("confidence") or "medium").strip().lower()
        if confidence not in {"high", "medium", "low"}:
            confidence = "medium"
        validated.append({
            "text": raw_text,
            "fact_ids": fact_ids,
            "metric_ids": metric_ids,
            "theory_ids": theory_ids,
            "claim_id": claim_id,
            "metric_version": metric_version,
            "boundary": _clean_text(str(item.get("boundary") or "")),
            "confidence": confidence,
        })
    return validated[:8]


def _validate_structured_sentences(text: str, context: dict) -> tuple[list[dict] | None, str]:
    """Compatibility parser for old and new model outputs with partial recovery."""
    parsed = _extract_json(text)
    if isinstance(parsed, dict):
        items = parsed.get("findings")
        if not isinstance(items, list):
            items = parsed.get("sentences")
        if not isinstance(items, list):
            items = parsed.get("insights")
        validated = _validated_response_items(items, context)
        if validated:
            return validated, ""
        if isinstance(items, list):
            return None, "no_usable_model_content"
    conclusion, findings = _parse_natural_output(text)
    natural_items = [conclusion, *findings] if conclusion else []
    validated = _validated_response_items(natural_items, context)
    if validated:
        return validated, ""
    return None, "no_usable_model_content"


def _factual_replay(context: dict, reason: str = "") -> dict:
    """生成带完整来源的本地事实回放，作为 AI 不可用时的唯一降级路径。"""
    facts = {
        str(fact["fact_id"]): fact
        for fact in context.get("facts", [])
        if isinstance(fact, dict) and fact.get("fact_id")
    }
    metric_version = str(context.get("metric_version") or "")

    def sentence(text: str, fact_ids: list[str], claim_id: str, boundary: str) -> dict:
        metric_ids = []
        for fact_id in fact_ids:
            metric_id = str(facts[fact_id].get("metric_id") or "")
            if metric_id and metric_id not in metric_ids:
                metric_ids.append(metric_id)
        return {
            "text": text,
            "fact_ids": fact_ids,
            "metric_ids": metric_ids,
            "claim_id": claim_id,
            "metric_version": metric_version,
            "boundary": boundary,
        }

    sentences = []
    keyboard_id = f"{context['date']}:keyboard"
    rhythm = context.get("rhythm_profile") if isinstance(context.get("rhythm_profile"), dict) else None
    tl = (rhythm.get("time_layers") or {}) if rhythm else {}
    base = (rhythm.get("baseline_reading") or {}) if rhythm else {}
    rung = (base.get("day_rung") or {}) if rhythm else {}
    signals = (rhythm.get("salient_signals") or []) if rhythm else []

    if rhythm and tl.get("engaged_minutes", 0) > 0:
        rung_label = rung.get("label") or ""
        present_m = round(float(tl.get("present_minutes") or 0))
        engaged_m = int(tl.get("engaged_minutes") or 0)
        silent_m = round(float(tl.get("silent_dwell_minutes") or 0))
        conc_text = (
            f"今天落在「{rung_label}」：键盘 {context['keyboard']:,} 次，"
            f"在场约 {present_m} 分钟、有效输入 {engaged_m} 分钟"
            + (f"（已剔除约 {silent_m} 分钟静默驻留）。" if silent_m >= 30 else "。")
        )
        sentences.append(sentence(
            conc_text,
            [fid for fid in (keyboard_id, f"{context['date']}:foreground") if fid in facts] or [keyboard_id],
            "A01",
            "按本地事件与前台区间核算，不代表输入内容或字数。",
        ))
        signal_fact_map = {
            "absolute_rung": (keyboard_id, "A01"),
            "volume_decomposition": (keyboard_id, "Q01"),
            "hero_work_wave": (f"{context['date']}:hourly-distribution", "Q02"),
            "channel_contrast": (keyboard_id, "A01"),
            "workflow_loop": (f"{context['date']}:foreground", "A03"),
            "silent_dwell_split": (f"{context['date']}:foreground", "A03"),
            "late_night_shift": (f"{context['date']}:hourly-distribution", "Q02"),
        }
        for sig in signals[:4]:
            sid = str(sig.get("signal_id") or "")
            headline = str(sig.get("headline") or "").strip()
            if not headline or sid == "absolute_rung":
                continue
            fid, cid = signal_fact_map.get(sid, (keyboard_id, "Q01"))
            if fid not in facts:
                fid = keyboard_id
            sentences.append(sentence(
                headline.rstrip("。") + "。",
                [fid],
                cid,
                "本地聚合特征提取，仅描述操作形状，不解释当时原因。",
            ))
    else:
        sentences.append(sentence(
            f"今天记录到 {context['keyboard']} 次键盘事件。",
            [keyboard_id],
            "A01",
            "只描述被捕获的键盘事件，不代表字数或输入内容。",
        ))

    if len(sentences) < 3:
        if context["mouse_split_available"]:
            sentences.append(sentence(
                f"今天记录到 {context['mouse_buttons']} 次鼠标点击和 {context['scroll_events']} 次滚轮事件。",
                [f"{context['date']}:mouse-buttons", f"{context['date']}:scroll"],
                "A02",
                "只描述点击与滚轮计数，不包含坐标或轨迹。",
            ))
        else:
            sentences.append(sentence(
                f"今天记录到 {context['mouse']} 次鼠标事件，旧口径无法拆分点击与滚轮。",
                [f"{context['date']}:mouse-legacy"],
                "A08",
                "历史鼠标事实无法拆分为点击与滚轮。",
            ))

        foreground_minutes = int(context.get("foreground_minutes") or 0)
        if foreground_minutes:
            sentences.append(sentence(
                f"今天前台共 {foreground_minutes} 分钟。",
                [f"{context['date']}:foreground"],
                "A03",
                "前台时长不等于实际使用、注意或工作时长。",
            ))

        top_hours = context.get("top_hours") or []
        if top_hours:
            peak_range = str(top_hours[0].get("range") or "")
            sentences.append(sentence(
                f"输入事件更集中在 {peak_range}。",
                [f"{context['date']}:hourly-distribution"],
                "Q02",
                "只描述事件的时间分布，不解释当时原因。",
            ))

    coverage = context.get("coverage") or {}
    if coverage.get("ratio") is not None:
        ratio = round(float(coverage.get("ratio") or 0) * 100)
        healthy = int(coverage.get("healthy_seconds") or 0)
        expected = int(coverage.get("expected_seconds") or 0)
        sentences.append(sentence(
            f"健康覆盖为 {ratio}%（{healthy}/{expected} 秒）。",
            [f"{context['date']}:coverage"],
            "A06",
            "覆盖只描述采集健康，不代表全天完整记录。",
        ))

    findings = [item["text"] for item in sentences[1:5]]
    result = {
        "ok": True,
        "fallback": True,
        "fallback_reason": reason or "provider_unavailable",
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "assistant": "本地事实回放",
        "model": "deterministic",
        "model_note": "模型未就绪或输出未通过来源合同，已改用本地规则回放；不调用模型，记录不会离开本机。",
        "provider": "rules",
        "interface": "POST /api/replay/jobs + GET /api/replay/jobs?id=...",
        "scope": "day",
        "date": context["date"],
        "days": 1,
        "conclusion": sentences[0]["text"],
        "summary": context,
        "findings": findings,
        "judgments": findings,
        "suggestions": [],
        "provenance": {
            "metric_version": metric_version,
            "facts": context.get("facts", []),
            "fact_ids": [fact["fact_id"] for fact in context.get("facts", [])],
            "metric_ids": sorted({fact.get("metric_id") for fact in context.get("facts", [])}),
            "claim_id": sentences[0]["claim_id"],
            "boundary": "descriptive_personal_recall_only",
        },
        "sentences": sentences,
        "raw_text": "",
    }
    if rhythm:
        result["rhythm_profile"] = rhythm
    return result


def _research_context() -> list[dict]:
    """Return the reviewed local knowledge cards available to the model."""
    from interaction_rhythm.theory_catalog import REVIEWED_THEORY_CARDS

    return [card.as_public_dict() for card in REVIEWED_THEORY_CARDS]


def _ai_context_payload(context: dict, include_research: bool = True) -> dict:
    """构造唯一的 AI 出站数据合同；预览和实际 prompt 必须共用它。"""
    payload = {
        "date": context.get("date"),
        "metric_version": context.get("metric_version"),
        "keyboard": int(context.get("keyboard") or 0),
        "mouse": int(context.get("mouse") or 0),
        "mouse_buttons": int(context.get("mouse_buttons") or 0),
        "scroll_events": int(context.get("scroll_events") or 0),
        "mouse_split_available": bool(context.get("mouse_split_available")),
        "responses": int(context.get("responses") or 0),
        "input_type": context.get("input_type") or "",
        "keyboard_ratio_percent": int(context.get("kb_ratio") or 0),
        "foreground_minutes": int(context.get("foreground_minutes") or 0),
        "peak_hour": context.get("peak_hour"),
        "peak_range": context.get("peak_range") or "",
        "coverage": context.get("coverage") or {},
        "hourly_distribution": context.get("top_hours") or [],
        "application_aggregates": context.get("top_apps") or [],
        "foreground_segments": context.get("segments") or [],
        "personal_comparison": context.get("comparison") or {},
        "facts": context.get("facts") or [],
    }
    rhythm = context.get("rhythm_profile")
    if isinstance(rhythm, dict) and rhythm:
        payload["rhythm_profile"] = compact_day_profile_for_ai(rhythm)
    if include_research:
        payload["research_context"] = context.get("research_context") or _research_context()
    return payload


DEFAULT_AGENT_PROMPT = (
    "你是个人交互节律分析助手，以冷静、克制、像贴身管家一样的当代白话中文汇报今天的数字节律。"
    "输入包含四层时长（前台驻留、在场时长、有效输入分钟、静默挂机剥离）、绝对强度档位、真实连续工作波次、"
    "应用通道指纹（产出主力/浏览查阅/点选协作）、主干 A↔B 切换回路、28日个人参照（总量=时长×密度恒等分解）"
    "以及已筛选的 salient_signals 强信号和研究卡片。"
    "写法要求：先用一句凝练判断定性全天形状（点出绝对档位、在场与有效输入关系，以及相对近期中位是时长驱动还是密度驱动）；"
    "接着只围绕 salient_signals 中最突出的 2-4 个强反差、主波次或主干回路展开，具体到起止时间、应用名、键/分密度或往返次数，"
    "平庸指标不硬凑、不念流水账、不堆防御套话。"
    "如果本轮提供了本地只读下钻工具（get_wave_detail、get_app_history、get_period_comparison、get_day_switches），"
    "当你需要核实某段高密波次的 5 分钟起伏、某个主力应用近 14 天走势或高频回路停留时长时，主动调用 1-3 次拿到实数后再总结。"
    "边界要求：讨论节律、连续性、切换、密度、专注或疲劳时使用“可能”“看起来”“值得回想”等概率措辞；"
    "研究卡片只作解释视角，只引用真正使用过的 theory_id；不得虚构输入内容、窗口内容或具体任务，"
    "不得做医学或人格诊断，不得与其他用户排名，不得声称采集全天完整或绝对私密，不输出内部推理过程。"
    "只输出一个 JSON 对象：conclusion 为一句核心判断；findings 为 3-5 个对象，每项含 text、fact_ids、theory_ids、confidence；"
    "reflection_questions 为 1-2 个回想问题，口吻温和开放（如以“想起”“当时”“是不是”开头），紧扣具体波次、应用或密度反差，不质问不臆测内容；"
    "suggestions 为 1-2 个低成本可执行动作；references 为使用过的 theory_id 数组。"
    "fact_ids 和 theory_ids 只能从用户数据中选择。"
)


def agent_prompt_override() -> str:
    """返回用户在设置页自定义的 Agent 提示词；未设置时返回空字符串。"""
    try:
        from settings import get_settings

        value = str(get_settings().get("ai_agent_prompt") or "").strip()
        return value or ""
    except Exception:
        return ""


def current_agent_prompt() -> str:
    """返回当前生效的 Agent 提示词（自定义优先，否则内置默认）。"""
    return agent_prompt_override() or DEFAULT_AGENT_PROMPT


def _build_ai_messages(context: dict) -> list[dict]:
    """Build the production prompt for an evidence-rich daily interpretation."""
    system = current_agent_prompt()
    user = (
        "分析以下本地聚合记录。紧扣真实波次、四层时长、通道反差与显著信号，避免空泛套话：\n"
        + json.dumps(_ai_context_payload(context), ensure_ascii=False)
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def ai_context_preview(db, date: str | None = None) -> dict:
    """返回不含密钥的 provider 状态与实际聚合出站字段预览。"""
    context = _compact_day_context(db, date or datetime.now().strftime("%Y-%m-%d"))
    config = load_ai_config()
    payload = _ai_context_payload(context)
    return {
        "ok": True,
        "date": context["date"],
        "provider": config.provider,
        "base_url": public_base_url(config.base_url),
        "model": config.model,
        "cloud_enabled": bool(config.cloud_enabled),
        "key_configured": bool(config.api_key),
        "fields": list(payload.keys()),
        "excluded_fields": [
            "key_values",
            "input_text",
            "mouse_coordinates",
            "screenshots",
            "window_titles",
            "browser_page_content",
        ],
        "payload": payload,
    }


def _normalize_list(value) -> list[str]:
    if isinstance(value, list):
        return [_clean_text(str(item).strip()) for item in value if str(item).strip()]
    if isinstance(value, str):
        lines = [line.strip(" -\t0123456789.、") for line in value.splitlines()]
        return [_clean_text(line) for line in lines if line]
    return []


def _clean_text(text: str) -> str:
    cleaned = str(text or "")
    cleaned = cleaned.strip().strip('"').strip("'")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.strip()


def _safe_text_list(value, limit: int) -> list[str]:
    values = value if isinstance(value, list) else ([value] if isinstance(value, str) else [])
    result = []
    for item in values:
        text = _clean_text(str(item.get("text") if isinstance(item, dict) else item or ""))
        if text and not _contains_forbidden_output(text) and text not in result:
            result.append(text)
    return result[:limit]


def _parse_ai_response(text: str, context: dict) -> tuple[dict | None, str]:
    """Parse the richer response contract while accepting older or natural output."""
    parsed = _extract_json(text)
    if not isinstance(parsed, dict):
        conclusion, findings = _parse_natural_output(text)
        if not conclusion or _contains_forbidden_output(conclusion):
            return None, "no_usable_model_content"
        return {
            "conclusion": conclusion,
            "insights": _validated_response_items(findings, context),
            "reflection_questions": [],
            "suggestions": [],
            "references": [],
            "confidence": "medium",
        }, ""

    candidates = parsed.get("findings")
    if not isinstance(candidates, list):
        candidates = parsed.get("insights")
    if not isinstance(candidates, list):
        candidates = parsed.get("sentences")
    insights = _validated_response_items(candidates, context)

    conclusion = _clean_text(str(parsed.get("conclusion") or parsed.get("summary") or ""))
    if conclusion and _contains_forbidden_output(conclusion):
        conclusion = ""
    if not conclusion and insights:
        conclusion = insights[0]["text"]
    if not conclusion:
        return None, "no_usable_model_content"

    research = {
        str(item.get("theory_id")): item
        for item in context.get("research_context", [])
        if isinstance(item, dict) and item.get("theory_id")
    }
    reference_ids = []
    raw_references = parsed.get("references") if isinstance(parsed.get("references"), list) else []
    for value in raw_references:
        theory_id = str(value.get("theory_id") if isinstance(value, dict) else value or "").strip()
        if theory_id in research and theory_id not in reference_ids:
            reference_ids.append(theory_id)
    for item in insights:
        for theory_id in item.get("theory_ids", []):
            if theory_id in research and theory_id not in reference_ids:
                reference_ids.append(theory_id)

    confidence = str(parsed.get("confidence") or "medium").strip().lower()
    if confidence not in {"high", "medium", "low"}:
        confidence = "medium"
    return {
        "conclusion": conclusion,
        "insights": insights[:5],
        "reflection_questions": _safe_text_list(
            parsed.get("reflection_questions") or parsed.get("questions"), 2
        ),
        "suggestions": _safe_text_list(parsed.get("suggestions") or parsed.get("actions"), 2),
        "references": [research[theory_id] for theory_id in reference_ids[:3]],
        "confidence": confidence,
    }, ""


def _parse_natural_output(text: str) -> tuple[str, list[str]]:
    """解析自然语言输出：第一句=结论，其余=线索"""
    cleaned = _clean_text(text or "")
    if not cleaned:
        return "", []

    # 按句号/换行拆分
    sentences = re.split(r'[。\n]+', cleaned)
    sentences = [s.strip() for s in sentences if s.strip() and len(s.strip()) > 4]

    if not sentences:
        return "", []

    conclusion = sentences[0]
    findings = sentences[1:4]  # 最多3条线索

    return conclusion, findings


def _fallback_parse(text: str) -> tuple[str, list[str]]:
    """解析自然语言输出：按行拆分"""
    lines = [line.strip(" -\t0123456789.、") for line in (text or "").splitlines()]
    lines = [_clean_text(line) for line in lines if line and len(line) > 4]
    if not lines:
        return "今天的数据形状还比较轻。", []
    conclusion = lines[0]
    findings = lines[1:4]
    return conclusion, findings


def _chat_text_from_response(data: dict) -> str:
    try:
        message = data["choices"][0]["message"]
        return str(message.get("content") or message.get("reasoning_content") or "").strip()
    except (KeyError, IndexError, TypeError, AttributeError):
        pass
    message = data.get("message") if isinstance(data, dict) else None
    if isinstance(message, dict):
        content = str(message.get("content") or "").strip()
        if content:
            return content
        thinking = str(message.get("thinking") or "").strip()
        if thinking:
            cleaned = re.sub(r"^\s*(嗯|好|首先)[，,。]?.*?(?=\n\n|。)", "", thinking, flags=re.S).strip()
            return cleaned or thinking
    return ""

_AGENT_TOOL_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "get_wave_detail",
            "description": "下钻查看指定日期某段时间波次内的应用构成、5 分钟强度切片与切换回路（只读聚合，不含内容或标题）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {"type": "string", "description": "日期，格式 YYYY-MM-DD"},
                    "start_hhmm": {"type": "string", "description": "开始时刻，格式 HH:MM"},
                    "end_hhmm": {"type": "string", "description": "结束时刻，格式 HH:MM"},
                },
                "required": ["date", "start_hhmm", "end_hhmm"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_app_history",
            "description": "下钻查看某个应用近 N 天（3-30 天）每天的有效输入分钟、键盘量和键盘密度走势。",
            "parameters": {
                "type": "object",
                "properties": {
                    "app_name": {"type": "string", "description": "应用进程名或展示名，如 Antigravity 或 chrome.exe"},
                    "end_date": {"type": "string", "description": "截止日期，格式 YYYY-MM-DD"},
                    "days": {"type": "integer", "description": "回看天数，3 到 30，默认 14"},
                },
                "required": ["app_name", "end_date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_period_comparison",
            "description": "下钻查看近 28 天个人分位基线（全样本与同工作日/周末组）、最密 3 天和最轻 3 天。",
            "parameters": {
                "type": "object",
                "properties": {
                    "end_date": {"type": "string", "description": "基准日期，格式 YYYY-MM-DD"},
                    "days": {"type": "integer", "description": "参考跨度天数，7 到 60，默认 28"},
                },
                "required": ["end_date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_day_switches",
            "description": "下钻查看某天的主干 A↔B 往返回路与最长连续单应用停留段。",
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {"type": "string", "description": "日期，格式 YYYY-MM-DD"},
                    "top_n": {"type": "integer", "description": "返回前几条往返回路，1 到 12，默认 8"},
                },
                "required": ["date"],
            },
        },
    },
]


def _execute_agent_tool(db, tool_name: str, raw_arguments, hidden_apps=()) -> dict:
    """严格白名单执行 L3 本地只读下钻工具，返回聚合 JSON 字典。"""
    if isinstance(raw_arguments, str):
        try:
            args = json.loads(raw_arguments) if raw_arguments.strip() else {}
        except json.JSONDecodeError:
            return {"ok": False, "error": "invalid_tool_arguments"}
    elif isinstance(raw_arguments, dict):
        args = raw_arguments
    else:
        args = {}

    try:
        if tool_name == "get_wave_detail":
            data = tool_get_wave_detail(
                db,
                str(args.get("date") or ""),
                str(args.get("start_hhmm") or "00:00"),
                str(args.get("end_hhmm") or "23:59"),
                hidden_apps=hidden_apps,
            )
            return {"ok": True, "data": data}
        if tool_name == "get_app_history":
            data = tool_get_app_history(
                db,
                str(args.get("app_name") or ""),
                str(args.get("end_date") or datetime.now().strftime("%Y-%m-%d")),
                int(args.get("days") or 14),
                hidden_apps=hidden_apps,
            )
            return {"ok": True, "data": data}
        if tool_name == "get_period_comparison":
            data = tool_get_period_comparison(
                db,
                str(args.get("end_date") or datetime.now().strftime("%Y-%m-%d")),
                int(args.get("days") or 28),
                hidden_apps=hidden_apps,
            )
            return {"ok": True, "data": data}
        if tool_name == "get_day_switches":
            data = tool_get_day_switches(
                db,
                str(args.get("date") or datetime.now().strftime("%Y-%m-%d")),
                int(args.get("top_n") or 8),
                hidden_apps=hidden_apps,
            )
            return {"ok": True, "data": data}
        return {"ok": False, "error": f"unsupported_tool:{tool_name}"}
    except Exception as exc:
        return {"ok": False, "error": f"tool_error:{type(exc).__name__}"}


def _collect_grounding_tokens(obj, numbers: set[float], times: set[str]) -> None:
    if isinstance(obj, bool) or obj is None:
        return
    if isinstance(obj, (int, float)):
        val = float(obj)
        numbers.add(val)
        numbers.add(round(val))
        numbers.add(round(val, 1))
        numbers.add(round(val, 2))
        if val > 0:
            # 允许模型将分钟换算成小时、秒换算成分钟、或小数占比换算成百分比
            numbers.add(round(val / 60.0, 1))
            numbers.add(round(val / 60.0))
            if val <= 1.0:
                numbers.add(round(val * 100.0))
                numbers.add(round(val * 100.0, 1))
        return
    if isinstance(obj, str):
        for tm in re.findall(r"\b\d{2}:\d{2}\b", obj):
            times.add(tm)
        for num in re.findall(r"(?<![A-Za-z0-9_])(\d+(?:,\d{3})*(?:\.\d+)?)", obj):
            try:
                val = float(num.replace(",", ""))
                numbers.add(val)
                numbers.add(round(val))
                numbers.add(round(val, 1))
            except ValueError:
                pass
        return
    if isinstance(obj, dict):
        for v in obj.values():
            _collect_grounding_tokens(v, numbers, times)
        return
    if isinstance(obj, (list, tuple, set)):
        for v in obj:
            _collect_grounding_tokens(v, numbers, times)


def _audit_grounding(
    response: dict,
    evidence_obj: dict,
    tool_trace: list[dict],
    tool_outputs: list[dict],
) -> dict:
    """确定性数字与时刻落点审计：核对输出结论与线索中的关键数值是否可溯源至证据包或工具回传。"""
    source_nums: set[float] = set()
    source_times: set[str] = set()
    _collect_grounding_tokens(evidence_obj, source_nums, source_times)
    _collect_grounding_tokens(tool_outputs, source_nums, source_times)

    texts = [str(response.get("conclusion") or "")]
    for item in response.get("insights") or []:
        if isinstance(item, dict):
            texts.append(str(item.get("text") or ""))
    combined = "\n".join(texts)

    # 跳过日期串 YYYY-MM-DD 和指标/理论编号（如 A01/Q02/R1/T01）
    scrubbed = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", " ", combined)
    scrubbed = re.sub(r"\b[A-Z]{1,4}-?\d{1,3}\b", " ", scrubbed)

    checked = 0
    grounded = 0
    ungrounded: list[str] = []

    for tm in re.findall(r"\b\d{2}:\d{2}\b", scrubbed):
        checked += 1
        if tm in source_times or any(tm[:2] == st[:2] for st in source_times):
            grounded += 1
        elif tm not in ungrounded:
            ungrounded.append(tm)
    scrubbed = re.sub(r"\b\d{2}:\d{2}\b", " ", scrubbed)

    for raw_num in re.findall(r"(?<![A-Za-z0-9_])(\d+(?:,\d{3})*(?:\.\d+)?)", scrubbed):
        try:
            val = float(raw_num.replace(",", ""))
        except ValueError:
            continue
        # 仅审计有实质信息量的数值（>=10 或带小数点，跳过“1-2个”“3段”等自然修辞数词）
        if val < 10 and "." not in raw_num:
            continue
        checked += 1
        tol = max(1.0, abs(val) * 0.03) if val >= 20 else 0.15
        if any(abs(val - s) <= tol for s in source_nums):
            grounded += 1
        elif raw_num not in ungrounded:
            ungrounded.append(raw_num)

    ratio = round(grounded / checked, 2) if checked else 1.0
    return {
        "tool_calls_used": len(tool_trace),
        "tools": [item.get("tool") for item in tool_trace],
        "checked_numbers": checked,
        "grounded_numbers": grounded,
        "verified_ratio": ratio,
        "ungrounded_samples": ungrounded[:4],
    }


def _call_openai_compatible_raw(
    messages: list[dict],
    provider: str,
    api_key: str,
    base_url: str,
    model: str,
    header_mode: str = "authorization",
    timeout: int | None = None,
    thinking_enabled: bool = False,
    tools: list[dict] | None = None,
) -> dict:
    if timeout is None:
        timeout = load_ai_config().timeout
    payload: dict = {
        "model": model,
        "messages": messages,
        "temperature": 0.35,
        "max_tokens": 1200,
        "stream": False,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"
    else:
        payload["response_format"] = {"type": "json_object"}
    if provider == "deepseek" and thinking_enabled:
        payload["enable_thinking"] = True

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        _clean_url(base_url),
        data=body,
        headers=_headers(api_key, header_mode),
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8", errors="replace")
            http_status = int(getattr(response, "status", 200))
    except urllib.error.HTTPError as exc:
        error_body = exc.read().decode("utf-8", errors="replace")
        err = RuntimeError(f"{_provider_name(provider)} API {exc.code}: {error_body[:240]}")
        err.http_status = exc.code  # type: ignore[attr-defined]
        raise err from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"{_provider_name(provider)}连接失败：{exc.reason}") from exc

    data = json.loads(raw)
    choice_msg = {}
    try:
        choice_msg = data["choices"][0]["message"] or {}
    except (KeyError, IndexError, TypeError, AttributeError):
        choice_msg = {}
    tool_calls = choice_msg.get("tool_calls") if isinstance(choice_msg, dict) else None
    if not isinstance(tool_calls, list):
        tool_calls = []
    text = _chat_text_from_response(data)
    if not text and not tool_calls:
        raise RuntimeError(f"{_provider_name(provider)}返回为空")
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        usage = {}
    return {
        "message": choice_msg if isinstance(choice_msg, dict) else {},
        "text": text,
        "tool_calls": tool_calls,
        "usage": {
            key: int(value)
            for key, value in usage.items()
            if isinstance(key, str) and isinstance(value, int) and not isinstance(value, bool)
        },
        "http_status": http_status,
    }


def _call_openai_compatible_detailed(
    messages: list[dict],
    provider: str,
    api_key: str,
    base_url: str,
    model: str,
    header_mode: str = "authorization",
    timeout: int | None = None,
    thinking_enabled: bool = False,
) -> dict:
    raw = _call_openai_compatible_raw(
        messages,
        provider,
        api_key,
        base_url,
        model,
        header_mode=header_mode,
        timeout=timeout,
        thinking_enabled=thinking_enabled,
        tools=None,
    )
    if not raw["text"]:
        raise RuntimeError(f"{_provider_name(provider)}返回为空")
    return {
        "text": raw["text"],
        "usage": raw["usage"],
        "http_status": raw["http_status"],
    }


def _call_openai_compatible(
    messages: list[dict],
    provider: str,
    api_key: str,
    base_url: str,
    model: str,
    header_mode: str = "authorization",
    timeout: int | None = None,
    thinking_enabled: bool = False,
) -> str:
    return _call_openai_compatible_detailed(
        messages,
        provider,
        api_key,
        base_url,
        model,
        header_mode,
        timeout,
        thinking_enabled,
    )["text"]


def _call_mimo(messages: list[dict]) -> str:
    api_key = os.getenv("MIMO_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("未配置 MIMO_API_KEY")
    model = os.getenv("MIMO_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
    return _call_openai_compatible(
        messages,
        "mimo",
        api_key,
        os.getenv("MIMO_BASE_URL", DEFAULT_BASE_URL),
        model,
        os.getenv("MIMO_AUTH_HEADER", ""),
    )


def _select_ai_provider() -> tuple[str, str, str]:
    config = load_ai_config()
    return config.provider, config.base_url, config.model


def _call_ai(
    messages: list[dict],
    timeout: int | None = None,
    thinking_enabled: bool | None = None,
) -> tuple[str, str, str]:
    config = load_ai_config()
    if thinking_enabled is None:
        thinking_enabled = bool(config.thinking_enabled)
    provider, base_url, model = config.provider, config.base_url, config.model
    if not config.cloud_enabled or not config.api_key:
        raise RuntimeError(
            "未配置 AI API Key：请在设置中填写所选服务的 API Key，"
            "或导出数据后交给外部 AI 分析。"
        )
    if not base_url or not model:
        raise RuntimeError("云端 AI 缺少 base URL 或 model")
    return (
        _call_openai_compatible(
            messages,
            provider,
            config.api_key,
            base_url,
            model,
            timeout=timeout,
            thinking_enabled=thinking_enabled,
        ),
        provider,
        model,
    )


_REAL_CALL_AI = _call_ai


def _call_ai_agent_loop(
    messages: list[dict],
    db=None,
    hidden_apps=(),
    timeout: int | None = None,
    thinking_enabled: bool | None = None,
    max_rounds: int = 3,
) -> tuple[str, str, str, list[dict], list[dict]]:
    """L3 本地只读工具下钻循环：支持最多 max_rounds 轮工具调用，不兼容或被 mock 时平滑退回单轮 _call_ai。"""
    if db is None or not hasattr(db, "_conn") or _call_ai is not _REAL_CALL_AI:
        raw_text, provider, model = _call_ai(
            messages,
            timeout=timeout,
            thinking_enabled=thinking_enabled,
        )
        return raw_text, provider, model, [], []

    config = load_ai_config()
    if thinking_enabled is None:
        thinking_enabled = bool(config.thinking_enabled)
    provider, base_url, model = config.provider, config.base_url, config.model
    if not config.cloud_enabled or not config.api_key:
        raise RuntimeError(
            "未配置 AI API Key：请在设置中填写所选服务的 API Key，"
            "或导出数据后交给外部 AI 分析。"
        )
    if not base_url or not model:
        raise RuntimeError("云端 AI 缺少 base URL 或 model")

    conv = list(messages)
    tool_trace: list[dict] = []
    tool_outputs: list[dict] = []

    for round_idx in range(max(1, int(max_rounds))):
        try:
            step = _call_openai_compatible_raw(
                conv,
                provider,
                config.api_key,
                base_url,
                model,
                timeout=timeout,
                thinking_enabled=thinking_enabled,
                tools=_AGENT_TOOL_SCHEMAS,
            )
        except RuntimeError as exc:
            status = getattr(exc, "http_status", None)
            # 远端模型网关不支持 function calling（常见 400/422）时，首轮无感退回普通 JSON 调用
            if round_idx == 0 and status in (400, 404, 422):
                raw_text, prov, mod = _call_ai(
                    messages,
                    timeout=timeout,
                    thinking_enabled=thinking_enabled,
                )
                return raw_text, prov, mod, [], []
            raise

        tool_calls = step.get("tool_calls") or []
        if not tool_calls:
            return step["text"], provider, model, tool_trace, tool_outputs

        assistant_msg = {
            "role": "assistant",
            "content": step["message"].get("content") or "",
            "tool_calls": tool_calls,
        }
        conv.append(assistant_msg)

        for tc in tool_calls[:4]:
            tc_id = str(tc.get("id") or f"call_{round_idx}_{len(tool_trace)}")
            fn = tc.get("function") or {}
            fn_name = str(fn.get("name") or "").strip()
            fn_args = fn.get("arguments")
            t0 = time.perf_counter()
            res = _execute_agent_tool(db, fn_name, fn_args, hidden_apps=hidden_apps)
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            tool_trace.append({
                "tool": fn_name,
                "ok": bool(res.get("ok")),
                "duration_ms": elapsed_ms,
            })
            if res.get("ok") and res.get("data"):
                tool_outputs.append(res["data"])
            conv.append({
                "role": "tool",
                "tool_call_id": tc_id,
                "name": fn_name,
                "content": json.dumps(res, ensure_ascii=False),
            })

    # 已达下钻轮次上限，收尾强制输出 JSON 结论（不再带 tools）
    conv.append({
        "role": "user",
        "content": "下钻数据已齐全，请直接输出最终 JSON 对象，不要再调用工具。",
    })
    final = _call_openai_compatible_raw(
        conv,
        provider,
        config.api_key,
        base_url,
        model,
        timeout=timeout,
        thinking_enabled=thinking_enabled,
        tools=None,
    )
    return final["text"], provider, model, tool_trace, tool_outputs


def mimo_day_replay(db, date: str | None = None) -> dict:
    """Generate a day replay with MiMo using only aggregate local activity data."""
    try:
        date = datetime.fromisoformat(date or "").strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        date = datetime.now().strftime("%Y-%m-%d")

    context = _compact_day_context(db, date)
    context["research_context"] = _research_context()
    hidden_apps = _load_hidden_apps()

    try:
        raw_text, provider, model, tool_trace, tool_outputs = _call_ai_agent_loop(
            _build_ai_messages(context),
            db=db,
            hidden_apps=hidden_apps,
        )
    except Exception as exc:
        return _factual_replay(context, f"provider_error:{type(exc).__name__}")

    response, validation_error = _parse_ai_response(raw_text, context)
    if not response:
        return _factual_replay(context, validation_error)

    grounding = _audit_grounding(response, _ai_context_payload(context, include_research=False), tool_trace, tool_outputs)
    insights = response["insights"]
    findings = [item["text"] for item in insights]
    referenced_fact_ids = sorted({
        fact_id for item in insights for fact_id in item.get("fact_ids", [])
    })
    referenced_metric_ids = sorted({
        metric_id for item in insights for metric_id in item.get("metric_ids", [])
    })
    result = {
        "ok": True,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "assistant": f"{_provider_name(provider, model)}手感回放",
        "model": model,
        "model_note": _provider_note(provider),
        "provider": provider,
        "interface": "POST /api/replay/jobs + GET /api/replay/jobs?id=...",
        "scope": "day",
        "date": date,
        "days": 1,
        "conclusion": response["conclusion"],
        "summary": context,
        "findings": findings,
        "judgments": findings,
        "insights": insights,
        "reflection_questions": response["reflection_questions"],
        "suggestions": response["suggestions"],
        "references": response["references"],
        "confidence": response["confidence"],
        "model_used": True,
        "fallback": False,
        "tool_trace": tool_trace,
        "grounding": grounding,
        "provenance": {
            "metric_version": context.get("metric_version"),
            "facts": context.get("facts", []),
            "fact_ids": referenced_fact_ids,
            "metric_ids": referenced_metric_ids,
            "boundary": "aggregate_data_with_cautious_interpretation",
            "available_fact_ids": [fact["fact_id"] for fact in context.get("facts", [])],
            "tool_calls_used": len(tool_trace),
        },
        "sentences": insights,
        "raw_text": raw_text,
    }
    if context.get("rhythm_profile"):
        result["rhythm_profile"] = context["rhythm_profile"]
    return result


def agent_evidence_payload(feed: dict, db=None) -> dict:
    """Build the outbound whitelist for weekly Agent deep reads."""
    packet = feed.get("evidence_pack") or {}
    facts = [
        {
            key: fact[key]
            for key in ("fact_id", "metric_id", "metric_version", "value", "unit")
            if key in fact
        }
        for fact in packet.get("facts", [])
        if isinstance(fact, dict)
    ]
    observations = [
        {
            key: item[key]
            for key in (
                "observation_id",
                "kind",
                "result",
                "conclusion",
                "prompt",
                "boundary",
                "fact_ids",
                "metric_ids",
                "claim_ids",
            )
            if key in item
        }
        for item in feed.get("observations", [])
        if isinstance(item, dict)
    ]
    payload = {
        "framework_version": packet.get("framework_version"),
        "purpose": packet.get("purpose"),
        "range": packet.get("range"),
        "coverage_gate": packet.get("coverage_gate"),
        "anchor_date": packet.get("anchor_date"),
        "facts": facts,
        "reference_status": packet.get("reference_status"),
        "observations": observations,
        "research_context": _research_context(),
        "user_corrections": feed.get("user_corrections", []),
    }
    if feed.get("daily_evidence"):
        payload["daily_evidence"] = feed["daily_evidence"]
    range_value = packet.get("range") or {}
    if db is not None and range_value.get("start") and range_value.get("end"):
        try:
            start = datetime.fromisoformat(str(range_value["start"]))
            end = datetime.fromisoformat(str(range_value["end"]))
            daily_summary = []
            current = start
            while current <= end and len(daily_summary) < 31:
                day = current.strftime("%Y-%m-%d")
                day_context = _compact_day_context(db, day)
                coverage = day_context.get("coverage") or {}
                top_apps = day_context.get("top_apps") or []
                daily_summary.append({
                    "date": day,
                    "input_events": int(day_context.get("responses") or 0),
                    "foreground_minutes": int(day_context.get("foreground_minutes") or 0),
                    "coverage_ratio": coverage.get("ratio"),
                    "coverage_status": coverage.get("status", "insufficient_data"),
                    "data_boundary": {
                        "peak_hour": day_context.get("peak_hour"),
                        "peak_range": day_context.get("peak_range"),
                        "top_hours": day_context.get("top_hours", []),
                        "segments": day_context.get("segments", []),
                    },
                    "top_app": top_apps[0].get("name", "") if top_apps else "",
                    "top_apps": top_apps[:3],
                })
                current += timedelta(days=1)
            payload["daily_summary"] = daily_summary
        except (TypeError, ValueError):
            pass
        if hasattr(db, "_conn"):
            try:
                week_rhythm = feed.get("rhythm_profile") or build_week_rhythm_profile(
                    db,
                    str(range_value["end"]),
                    int(range_value.get("days") or 7),
                    hidden_apps=_load_hidden_apps(),
                )
                if week_rhythm:
                    payload["week_rhythm"] = compact_week_profile_for_ai(week_rhythm)
            except Exception:
                pass
    return payload


def build_agent_deep_read_messages(feed: dict, db=None) -> list[dict]:
    payload = agent_evidence_payload(feed, db=db)
    override = agent_prompt_override()
    system = override or (
        "你是个人数字节律分析助手，以冷静、克制、高信息密度的当代白话中文总结本周节律。"
        "优先结合 week_rhythm 中的日键量五档分布、28日恒等分解（时长因子×密度因子）、工具重心迁移、"
        "主干 A↔B 往返回路、黄金小时与 salient_signals 强信号，只讲最值得回看的 2-4 个结构性变化，平庸数据不硬凑。"
        "如果提供了本地只读下钻工具（get_wave_detail、get_app_history、get_period_comparison、get_day_switches），"
        "需要核实某天波次细节、核心应用 14 天趋势或某日切换回路时可主动调用 1-3 次。"
        "状态解释使用“可能”“看起来”“值得回想”等概率措辞，不把相关性写成因果。研究卡片只提供分析视角，只引用实际使用过的 theory_id。"
        "不得虚构输入内容、窗口内容或具体任务，不得做医学或人格诊断，不得与其他用户排名，"
        "不得声称采集全天完整或绝对私密。不要输出内部推理过程。"
        "如果 user_corrections 中存在 correction，优先采用 corrected_text 的表述；"
        "ignore 或 retract 的观察不得出现在输出中。"
        "你的回复必须是一个 JSON 对象，键固定为 conclusion（字符串）、findings（数组，"
        "3-5 项，每项含 text、fact_ids、theory_ids、confidence）、reflection_questions"
        "（数组，1-2 项）、suggestions（数组，1-2 项）、references（数组，theory_id 字符串）。"
        "回想问题用温和开放的口吻，紧扣数据中具体的时间段、应用或密度变化，不假设具体工作内容，不用质问语气。"
        "不要输出 Markdown 代码块，不要输出解释文字，不要回显或复述输入数据。"
    )
    return [
        {"role": "system", "content": system},
        {
            "role": "user",
            "content": (
                "请分析以下本地聚合记录。数据如下：\n"
                + json.dumps(payload, ensure_ascii=False)
            ),
        },
    ]


def agent_deep_read(
    feed: dict,
    thinking_enabled: bool = False,
    timeout: int | None = None,
    db=None,
) -> dict:
    """Run a weekly AI analysis; deterministic observations remain the fallback."""
    if not isinstance(feed, dict) or not feed.get("observations"):
        result = dict(feed or {})
        result.update({
            "model_used": False,
            "fallback": True,
            "fallback_reason": "no_observations",
            "provider": "rules",
        })
        return result

    packet = feed.get("evidence_pack") or {}
    messages = build_agent_deep_read_messages(feed, db=db)
    try:
        raw_text, provider, model, tool_trace, tool_outputs = _call_ai_agent_loop(
            messages,
            db=db,
            hidden_apps=_load_hidden_apps(),
            timeout=timeout,
            thinking_enabled=thinking_enabled,
        )
    except Exception as exc:
        result = dict(feed)
        result.update({
            "model_used": False,
            "fallback": True,
            "fallback_reason": f"provider_error:{type(exc).__name__}",
            "provider": "rules",
            "thinking_enabled": bool(thinking_enabled),
        })
        return result

    agent_context = {
        "facts": packet.get("facts", []),
        "research_context": _research_context(),
        "metric_version": (
            packet["facts"][0].get("metric_version", "")
            if isinstance(packet.get("facts"), list) and packet["facts"]
            else ""
        ),
    }
    response, validation_error = _parse_ai_response(raw_text, agent_context)
    if not response:
        result = dict(feed)
        result.update({
            "model_used": False,
            "fallback": True,
            "fallback_reason": validation_error,
            "provider": "rules",
            "thinking_enabled": bool(thinking_enabled),
        })
        return result

    grounding = _audit_grounding(
        response,
        {"evidence_pack": packet, "rhythm_profile": feed.get("rhythm_profile") or {}},
        tool_trace,
        tool_outputs,
    )
    insights = response["insights"]
    result = {
        "ok": True,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "surface": "weekly_agent_deep_read",
        "model_used": True,
        "provider": provider,
        "model": model,
        "thinking_enabled": bool(thinking_enabled),
        "fallback": False,
        "scope": "weekly",
        "purpose": packet.get("purpose"),
        "range": packet.get("range"),
        "evidence_pack": packet,
        "conclusion": response["conclusion"],
        "observations": insights,
        "findings": [item["text"] for item in insights],
        "reflection_questions": response["reflection_questions"],
        "suggestions": response["suggestions"],
        "references": response["references"],
        "confidence": response["confidence"],
        "theory_context": response["references"],
        "user_corrections": feed.get("user_corrections", []),
        "tool_trace": tool_trace,
        "grounding": grounding,
        "provenance": {
            "metric_version": agent_context["metric_version"],
            "fact_ids": sorted({
                fact_id
                for item in insights
                for fact_id in item.get("fact_ids", [])
            }),
            "metric_ids": sorted({
                metric_id
                for item in insights
                for metric_id in item.get("metric_ids", [])
            }),
            "claim_ids": sorted({
                str(item.get("claim_id") or "").upper()
                for item in insights
                if item.get("claim_id")
            }),
            "available_fact_ids": [
                fact.get("fact_id")
                for fact in packet.get("facts", [])
                if isinstance(fact, dict)
            ],
            "tool_calls_used": len(tool_trace),
        },
        "sentences": insights,
        "raw_text": raw_text,
    }
    if feed.get("rhythm_profile"):
        result["rhythm_profile"] = feed["rhythm_profile"]
    return result
