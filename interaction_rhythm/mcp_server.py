"""扣舷-数字节律：零依赖原生 stdio MCP Server（公版内置）。

通过标准 JSON-RPC 2.0 over stdio（兼容 MCP 2024-11-05 / 2025-03-26 / 2025-06-18）
向外部 AI Agent（Antigravity / Codex / Claude Desktop / Cursor / Cherry Studio 等）
暴露只读聚合节律工具、原生报告提示词模板与静态资源。

设计原则：
- 零第三方依赖，纯 Python 标准库实现，不增加公版安装包体积。
- 严格只读模式打开 `tracker.db`（`mode=ro` + `PRAGMA query_only=ON`），不与后台采集守护抢写锁或端口。
- 自动兼容 Windows `--noconsole` (runw.exe) 重定向管道，并屏蔽意外 stdout 打印以防污染 JSON-RPC 帧。
- 严守隐私边界：绝不输出按键正文、窗口标题、鼠标坐标、可执行路径或任何凭据，严格遵守 `hidden_apps`。
"""
from __future__ import annotations

from calendar import monthrange
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import sys
from typing import Any, BinaryIO

from config import APP_NAME, APP_VERSION
from interaction_rhythm.report_prompt import (
    REPORT_PROMPT_VERSION,
    build_agent_bootstrap_prompt,
    build_mcp_report_prompt,
    get_report_prompt,
)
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
from interaction_rhythm.runtime_paths import resolve_data_dir

MCP_SERVER_NAME = "kouxian-digital-rhythm"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = "2024-11-05"

_SERVER_INSTRUCTIONS = (
    "这是「扣舷-数字节律」本地只读 MCP 服务。仅提供聚合的键鼠事件计数、四层时长、连续工作波次、"
    "应用通道指纹、A↔B 往返回路、28 日个人分位参照与采集覆盖；不包含输入内容、窗口标题、坐标或文件路径。"
    "生成日报/周报/月报时，优先拉取 `write_rhythm_report` 提示词或阅读 `rhythm://spec/report-prompt`，"
    "先用 `get_overview` 确认数据日期范围，再按需调用 `get_day_rhythm` / `get_period_report_data` 与局部下钻工具。"
)

_READONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "get_overview",
        "description": "查看本地数据库的记录日期范围、已记录天数、最近 7 天简况与隐私边界说明（开始分析前建议先调用）。",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": _READONLY_ANNOTATIONS,
    },
    {
        "name": "get_day_rhythm",
        "description": "读取指定日期的完整单日数字节律：四层时长（前台/在场/有效输入/静默剔除）、绝对强度档位、真实连续工作波次、应用通道指纹、A↔B 往返回路、28 日恒等分解与 Top 4 强信号。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {
                    "type": "string",
                    "description": "目标日期（YYYY-MM-DD）；留空默认取数据库最近有记录的日期（或今日）。",
                },
            },
            "additionalProperties": False,
        },
        "annotations": _READONLY_ANNOTATIONS,
    },
    {
        "name": "get_period_report_data",
        "description": "读取周报、月报或自定义跨度（1–31 天）的完整报告证据包：逐日强度谱与覆盖、日量五档分布、密集状态占比、主力工具份额迁移、主干 A↔B 回路、黄金小时、28 日恒等分解与 Top 4 强信号。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "period": {
                    "type": "string",
                    "enum": ["weekly", "monthly", "custom"],
                    "description": "周期类型：weekly（7 天，默认）、monthly（完整自然月或近 30 天）、custom（配合 days 使用）。",
                },
                "end_date": {
                    "type": "string",
                    "description": "截止日期（YYYY-MM-DD；monthly 也支持 YYYY-MM）；留空默认取最近有记录的日期。",
                },
                "days": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 31,
                    "description": "仅当 period='custom' 时生效的天数（1–31）。",
                },
            },
            "additionalProperties": False,
        },
        "annotations": _READONLY_ANNOTATIONS,
    },
    {
        "name": "get_wave_detail",
        "description": "下钻查看某天某段工作波次内的应用构成、5 分钟强度切片与切换回路。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "日期（YYYY-MM-DD）"},
                "start_hhmm": {"type": "string", "description": "开始时刻（HH:MM）"},
                "end_hhmm": {"type": "string", "description": "结束时刻（HH:MM）"},
            },
            "required": ["date", "start_hhmm", "end_hhmm"],
            "additionalProperties": False,
        },
        "annotations": _READONLY_ANNOTATIONS,
    },
    {
        "name": "get_app_history",
        "description": "下钻查看某个应用近 N 天（3–30 天）每天的有效输入分钟、键盘量与键盘密度走势。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_name": {"type": "string", "description": "应用名或进程名（如 Antigravity 或 chrome.exe）"},
                "end_date": {"type": "string", "description": "截止日期（YYYY-MM-DD）；留空默认最近有记录日期。"},
                "days": {"type": "integer", "minimum": 3, "maximum": 30, "description": "回看天数，默认 14。"},
            },
            "required": ["app_name"],
            "additionalProperties": False,
        },
        "annotations": _READONLY_ANNOTATIONS,
    },
    {
        "name": "get_period_comparison",
        "description": "下钻查看近 N 天（默认 28 天）个人分位基线（全样本与同工作日/周末组）、最密 3 天和最轻 3 天。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "end_date": {"type": "string", "description": "基准日期（YYYY-MM-DD）；留空默认最近有记录日期。"},
                "days": {"type": "integer", "minimum": 7, "maximum": 60, "description": "参考跨度天数，默认 28。"},
            },
            "additionalProperties": False,
        },
        "annotations": _READONLY_ANNOTATIONS,
    },
    {
        "name": "get_day_switches",
        "description": "下钻查看某天的主干 A↔B 往返回路与最长连续单应用停留段。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "日期（YYYY-MM-DD）；留空默认最近有记录日期。"},
                "top_n": {"type": "integer", "minimum": 1, "maximum": 12, "description": "返回前几条回路，默认 8。"},
            },
            "additionalProperties": False,
        },
        "annotations": _READONLY_ANNOTATIONS,
    },
]

PROMPT_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "write_rhythm_report",
        "description": "使用「扣舷-数字节律」内置报告规范（AB-LINE/0 + AB-VOICE/8 管家体），自动读取本机数据并撰写日报、周报或月报。",
        "arguments": [
            {
                "name": "period",
                "description": "报告周期：daily / weekly / monthly（默认 weekly）",
                "required": False,
            },
            {
                "name": "end_date",
                "description": "截止日期 YYYY-MM-DD（留空默认取最近有记录的日期）",
                "required": False,
            },
            {
                "name": "language",
                "description": "输出语言：zh / en（默认 zh）",
                "required": False,
            },
        ],
    },
    {
        "name": "daily_handfeel_review",
        "description": "快速复盘单日数字手感：查看四层时长、主波次与切换回路，给出克制的复盘与回想问题。",
        "arguments": [
            {
                "name": "date",
                "description": "目标日期 YYYY-MM-DD（留空默认今日或最近记录日）",
                "required": False,
            },
            {
                "name": "language",
                "description": "输出语言：zh / en（默认 zh）",
                "required": False,
            },
        ],
    },
]

RESOURCE_DEFINITIONS: list[dict[str, Any]] = [
    {
        "uri": "rhythm://spec/report-prompt",
        "name": "数字节律报告写作提示词",
        "description": "扣舷-数字节律内置的完整报告方法提示词（DR-REPORT/1.0 + AB-LINE/0 + AB-VOICE/8）。",
        "mimeType": "text/markdown",
    },
    {
        "uri": "rhythm://status/overview",
        "name": "本地数据概览与隐私边界",
        "description": "本地数据库的记录跨度、版本与隐私白名单声明（不含敏感路径或凭据）。",
        "mimeType": "application/json",
    },
]


def build_mcp_client_config(
    executable_path: Path | str | None = None,
    *,
    is_frozen: bool | None = None,
    script_path: Path | str | None = None,
) -> dict[str, Any]:
    """为任意用户的本机安装生成即插即用的 MCP 客户端配置（JSON + Codex TOML）。"""
    frozen = getattr(sys, "frozen", False) if is_frozen is None else bool(is_frozen)
    if frozen:
        command = str(Path(executable_path or sys.executable).resolve())
        args = ["--mcp"]
    else:
        command = str(Path(executable_path or sys.executable).resolve())
        main_py = Path(script_path) if script_path else (Path(__file__).resolve().parent.parent / "main.py")
        args = [str(main_py.resolve()), "--mcp"]

    mcp_servers = {
        "mcpServers": {
            "digital-rhythm": {
                "command": command,
                "args": args,
            }
        }
    }
    escaped_cmd = command.replace("\\", "\\\\")
    escaped_args = ", ".join('"' + item.replace("\\", "\\\\") + '"' for item in args)
    codex_toml = (
        "[mcp_servers.digital-rhythm]\n"
        f'command = "{escaped_cmd}"\n'
        f"args = [{escaped_args}]\n"
    )
    mcp_servers_json = json.dumps(mcp_servers, ensure_ascii=False, indent=2)
    return {
        "server_name": MCP_SERVER_NAME,
        "protocol_version": DEFAULT_PROTOCOL_VERSION,
        "prompt_version": REPORT_PROMPT_VERSION,
        "command": command,
        "args": args,
        "mcp_servers_json": mcp_servers_json,
        "codex_toml": codex_toml,
        "tools": [t["name"] for t in TOOL_DEFINITIONS],
        "prompts": [p["name"] for p in PROMPT_DEFINITIONS],
        "report_prompt_zh": get_report_prompt("zh"),
        "report_prompt_en": get_report_prompt("en"),
        "agent_bootstrap_prompt_zh": build_agent_bootstrap_prompt(
            mcp_servers_json=mcp_servers_json,
            codex_toml=codex_toml,
            language="zh",
        ),
        "agent_bootstrap_prompt_en": build_agent_bootstrap_prompt(
            mcp_servers_json=mcp_servers_json,
            codex_toml=codex_toml,
            language="en",
        ),
    }


def _resolve_default_data_dir() -> Path:
    root = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent
    return resolve_data_dir(root)


def _read_hidden_apps(data_dir: Path) -> list[str]:
    settings_path = data_dir / "settings.json"
    if not settings_path.exists():
        return []
    try:
        raw = json.loads(settings_path.read_text(encoding="utf-8"))
        items = raw.get("hidden_apps") if isinstance(raw, dict) else []
        return [str(v) for v in (items or []) if str(v or "").strip()]
    except Exception:
        return []


def _parse_iso_date(value: str | None, fallback: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return fallback
    try:
        return date.fromisoformat(raw[:10]).isoformat()
    except ValueError as exc:
        raise ValueError(f"日期格式需为 YYYY-MM-DD，收到：{raw}") from exc


class MCPServer:
    """无状态的只读 MCP 协议处理器（可被 stdio 循环或单元测试直接驱动）。"""

    def __init__(self, db_path: Path | None = None, data_dir: Path | None = None):
        self._data_dir = Path(data_dir) if data_dir is not None else (
            Path(db_path).parent if db_path is not None else _resolve_default_data_dir()
        )
        self._db_path = Path(db_path) if db_path is not None else (self._data_dir / "tracker.db")

    def _open_db(self):
        from db import DB

        if not self._db_path.exists():
            return None
        return DB(self._db_path, read_only=True)

    def _date_range_dict(self, db) -> dict[str, str | None]:
        try:
            dr = db.date_range()
            if isinstance(dr, (tuple, list)) and len(dr) >= 2:
                return {"start": dr[0], "end": dr[1]}
            if isinstance(dr, dict):
                return {"start": dr.get("min") or dr.get("start"), "end": dr.get("max") or dr.get("end")}
        except Exception:
            pass
        return {"start": None, "end": None}

    def _latest_date(self, db) -> str:
        today_str = datetime.now().strftime("%Y-%m-%d")
        if db is None:
            return today_str
        try:
            dr = self._date_range_dict(db)
            latest = str(dr.get("end") or "").strip()[:10]
            if latest:
                date.fromisoformat(latest)
                return latest
        except Exception:
            pass
        return today_str

    def _hidden_apps(self) -> list[str]:
        return _read_hidden_apps(self._data_dir)

    def _call_tool(self, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        args = arguments if isinstance(arguments, dict) else {}
        db = self._open_db()
        if db is None:
            return {
                "ok": False,
                "error": "尚未发现本地记录数据库（tracker.db）。请先运行「扣舷-数字节律」采集一段时间后再读取。",
                "app": APP_NAME,
                "version": APP_VERSION,
            }
        try:
            hidden = self._hidden_apps()
            latest = self._latest_date(db)

            if name == "get_overview":
                dr = self._date_range_dict(db)
                week = build_week_rhythm_profile(db, latest, days=7, hidden_apps=hidden)
                return {
                    "ok": True,
                    "app": APP_NAME,
                    "version": APP_VERSION,
                    "report_prompt_version": REPORT_PROMPT_VERSION,
                    "today": datetime.now().strftime("%Y-%m-%d"),
                    "latest_recorded_date": latest,
                    "date_range": dr,
                    "recent_7d_totals": week.get("totals") or {},
                    "recent_7d_signals": [
                        {"signal_id": s.get("signal_id"), "headline": s.get("headline")}
                        for s in (week.get("salient_signals") or [])[:4]
                    ],
                    "privacy_boundary": (
                        "仅包含本地聚合事件计数、四层时长、应用名（已按 hidden_apps 脱敏）与采集覆盖；"
                        "绝不包含按键正文、窗口标题、鼠标坐标、可执行路径或屏幕内容。"
                    ),
                }

            if name == "get_day_rhythm":
                target = _parse_iso_date(args.get("date"), latest)
                profile = build_day_rhythm_profile(db, target, hidden_apps=hidden)
                metrics = db.day_metrics(target)
                return {
                    "ok": True,
                    "date": target,
                    "coverage": metrics.get("coverage") or {},
                    "rhythm_profile": compact_day_profile_for_ai(profile),
                }

            if name == "get_period_report_data":
                period = str(args.get("period") or "weekly").strip().lower()
                raw_end = str(args.get("end_date") or "").strip()
                if period == "monthly":
                    if len(raw_end) == 7 and raw_end[4] == "-":
                        y, m = int(raw_end[:4]), int(raw_end[5:7])
                        day_count = monthrange(y, m)[1]
                        target_end = date(y, m, day_count).isoformat()
                    else:
                        target_end = _parse_iso_date(raw_end, latest)
                        dt_end = date.fromisoformat(target_end)
                        # 若落在自然月末则取整月，否则取近 30 天滚动月
                        last_day = monthrange(dt_end.year, dt_end.month)[1]
                        day_count = last_day if dt_end.day == last_day else 30
                elif period == "custom":
                    target_end = _parse_iso_date(raw_end, latest)
                    day_count = max(1, min(int(args.get("days") or 7), 31))
                else:
                    period = "weekly"
                    target_end = _parse_iso_date(raw_end, latest)
                    day_count = 7

                week_profile = build_week_rhythm_profile(db, target_end, days=day_count, hidden_apps=hidden)
                end_dt = date.fromisoformat(target_end)
                dates = [(end_dt - timedelta(days=offset)).isoformat() for offset in range(day_count - 1, -1, -1)]
                daily_coverage = []
                qualified_days = 0
                for d in dates:
                    cov = (db.day_metrics(d).get("coverage") or {})
                    ratio = cov.get("ratio")
                    status = cov.get("status", "insufficient_data")
                    if status == "verified" and isinstance(ratio, (int, float)) and float(ratio) >= 0.8:
                        qualified_days += 1
                    daily_coverage.append({"date": d, "status": status, "ratio": ratio})
                return {
                    "ok": True,
                    "period": period,
                    "range": {"start": dates[0], "end": dates[-1], "days": day_count},
                    "coverage_summary": {
                        "qualified_days": qualified_days,
                        "total_days": day_count,
                        "daily": daily_coverage,
                    },
                    "report_data": compact_week_profile_for_ai(week_profile),
                }

            if name == "get_wave_detail":
                target = _parse_iso_date(args.get("date"), latest)
                start_hhmm = str(args.get("start_hhmm") or "").strip()
                end_hhmm = str(args.get("end_hhmm") or "").strip()
                if not start_hhmm or not end_hhmm:
                    raise ValueError("必须提供 start_hhmm 和 end_hhmm（格式 HH:MM）")
                return {
                    "ok": True,
                    "data": tool_get_wave_detail(db, target, start_hhmm, end_hhmm, hidden_apps=hidden),
                }

            if name == "get_app_history":
                app_name = str(args.get("app_name") or "").strip()
                if not app_name:
                    raise ValueError("必须提供 app_name")
                target = _parse_iso_date(args.get("end_date"), latest)
                days = max(3, min(int(args.get("days") or 14), 30))
                return {
                    "ok": True,
                    "data": tool_get_app_history(db, app_name, target, days=days, hidden_apps=hidden),
                }

            if name == "get_period_comparison":
                target = _parse_iso_date(args.get("end_date"), latest)
                days = max(7, min(int(args.get("days") or 28), 60))
                return {
                    "ok": True,
                    "data": tool_get_period_comparison(db, target, days=days, hidden_apps=hidden),
                }

            if name == "get_day_switches":
                target = _parse_iso_date(args.get("date"), latest)
                top_n = max(1, min(int(args.get("top_n") or 8), 12))
                return {
                    "ok": True,
                    "data": tool_get_day_switches(db, target, top_n=top_n, hidden_apps=hidden),
                }

            raise KeyError(f"未知工具: {name}")
        finally:
            db.close()

    def _get_prompt(self, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        args = arguments if isinstance(arguments, dict) else {}
        if name == "write_rhythm_report":
            period = str(args.get("period") or "weekly").strip().lower()
            end_date = str(args.get("end_date") or "").strip()
            language = str(args.get("language") or "zh").strip().lower()
            text = build_mcp_report_prompt(period=period, end_date=end_date, language=language)
            return {
                "description": f"扣舷-数字节律 {period} 报告写作提示词",
                "messages": [
                    {
                        "role": "user",
                        "content": {"type": "text", "text": text},
                    }
                ],
            }
        if name == "daily_handfeel_review":
            target = str(args.get("date") or "").strip()
            language = str(args.get("language") or "zh").strip().lower()
            text = build_mcp_report_prompt(period="daily", end_date=target, language=language)
            return {
                "description": "扣舷-数字节律单日手感复盘提示词",
                "messages": [
                    {
                        "role": "user",
                        "content": {"type": "text", "text": text},
                    }
                ],
            }
        raise KeyError(f"未知提示词模板: {name}")

    def _read_resource(self, uri: str) -> dict[str, Any]:
        if uri == "rhythm://spec/report-prompt":
            return {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "text/markdown",
                        "text": get_report_prompt("zh"),
                    }
                ]
            }
        if uri == "rhythm://status/overview":
            overview = self._call_tool("get_overview", {})
            return {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(overview, ensure_ascii=False, indent=2),
                    }
                ]
            }
        raise KeyError(f"未知资源 URI: {uri}")

    def handle_request(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """处理单条 JSON-RPC 2.0 消息；通知（无 id）返回 None。"""
        if not isinstance(message, dict):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request"},
            }
        req_id = message.get("id")
        method = str(message.get("method") or "")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}

        # JSON-RPC Notification（无 id）：不回发响应
        if "id" not in message:
            return None

        def _ok(result: dict[str, Any]) -> dict[str, Any]:
            return {"jsonrpc": "2.0", "id": req_id, "result": result}

        def _err(code: int, msg: str) -> dict[str, Any]:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": msg}}

        try:
            if method == "initialize":
                client_ver = str(params.get("protocolVersion") or "").strip()
                negotiated = client_ver if client_ver in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
                return _ok({
                    "protocolVersion": negotiated,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "prompts": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                    },
                    "serverInfo": {
                        "name": MCP_SERVER_NAME,
                        "version": APP_VERSION,
                    },
                    "instructions": _SERVER_INSTRUCTIONS,
                })

            if method == "ping":
                return _ok({})

            if method == "tools/list":
                return _ok({"tools": TOOL_DEFINITIONS})

            if method == "tools/call":
                tool_name = str(params.get("name") or "").strip()
                tool_args = params.get("arguments")
                try:
                    payload = self._call_tool(tool_name, tool_args)
                    return _ok({
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(payload, ensure_ascii=False),
                            }
                        ],
                        "isError": not bool(payload.get("ok", True)),
                    })
                except KeyError as exc:
                    return _err(-32602, str(exc))
                except ValueError as exc:
                    return _ok({
                        "content": [{"type": "text", "text": json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)}],
                        "isError": True,
                    })

            if method == "prompts/list":
                return _ok({"prompts": PROMPT_DEFINITIONS})

            if method == "prompts/get":
                prompt_name = str(params.get("name") or "").strip()
                prompt_args = params.get("arguments")
                try:
                    return _ok(self._get_prompt(prompt_name, prompt_args))
                except KeyError as exc:
                    return _err(-32602, str(exc))

            if method == "resources/list":
                return _ok({"resources": RESOURCE_DEFINITIONS})

            if method == "resources/read":
                uri = str(params.get("uri") or "").strip()
                try:
                    return _ok(self._read_resource(uri))
                except KeyError as exc:
                    return _err(-32602, str(exc))

            return _err(-32601, f"Method not found: {method}")
        except Exception as exc:
            return _err(-32603, f"Internal error: {type(exc).__name__}: {exc}")


def _open_raw_stdio_windows() -> tuple[BinaryIO, BinaryIO]:
    """在 PyInstaller --noconsole (runw.exe) 环境下从 Win32 标准句柄恢复重定向管道。"""
    import ctypes
    import msvcrt

    kernel32 = ctypes.windll.kernel32
    kernel32.GetStdHandle.argtypes = [ctypes.c_ulong]
    kernel32.GetStdHandle.restype = ctypes.c_void_p
    STD_INPUT_HANDLE = 0xFFFFFFF6
    STD_OUTPUT_HANDLE = 0xFFFFFFF5
    INVALID_HANDLE = ctypes.c_void_p(-1).value

    in_stream = getattr(sys.stdin, "buffer", None)
    if in_stream is None:
        h_in = kernel32.GetStdHandle(STD_INPUT_HANDLE)
        if not h_in or h_in == INVALID_HANDLE:
            raise RuntimeError("MCP stdin handle unavailable")
        fd_in = msvcrt.open_osfhandle(int(h_in), os.O_RDONLY | os.O_BINARY)
        in_stream = os.fdopen(fd_in, "rb", buffering=0)

    out_stream = getattr(sys.stdout, "buffer", None)
    if out_stream is None:
        h_out = kernel32.GetStdHandle(STD_OUTPUT_HANDLE)
        if not h_out or h_out == INVALID_HANDLE:
            raise RuntimeError("MCP stdout handle unavailable")
        fd_out = msvcrt.open_osfhandle(int(h_out), os.O_WRONLY | os.O_BINARY)
        out_stream = os.fdopen(fd_out, "wb", buffering=0)

    return in_stream, out_stream


def _open_stdio_streams() -> tuple[BinaryIO, BinaryIO]:
    if sys.platform == "win32":
        in_stream, out_stream = _open_raw_stdio_windows()
    else:
        in_stream, out_stream = sys.stdin.buffer, sys.stdout.buffer
    return in_stream, out_stream


def _read_mcp_message(in_stream: BinaryIO) -> tuple[dict[str, Any] | None, str]:
    """同时支持换行分隔 JSON-RPC（MCP 默认）与 Content-Length 帧。"""
    while True:
        raw_line = in_stream.readline()
        if not raw_line:
            return None, "ndjson"
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            while True:
                hdr = in_stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = in_stream.read(length)
            if not body:
                return None, "lsp"
            return json.loads(body.decode("utf-8")), "lsp"
        return json.loads(stripped.decode("utf-8")), "ndjson"


def _write_mcp_message(out_stream: BinaryIO, payload: dict[str, Any], framing: str) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if framing == "lsp":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        out_stream.write(header + encoded)
    else:
        out_stream.write(encoded + b"\n")
    out_stream.flush()


def run_mcp_server(
    db_path: Path | None = None,
    data_dir: Path | None = None,
    *,
    in_stream: BinaryIO | None = None,
    out_stream: BinaryIO | None = None,
) -> int:
    """启动标准 stdio MCP 事件循环，直到 stdin EOF。"""
    if in_stream is None or out_stream is None:
        in_stream, out_stream = _open_stdio_streams()

    # 保护 MCP JSON-RPC stdout 通道：运行期间把意外的 Python print 重定向到 stderr / devnull
    orig_stdout = sys.stdout
    try:
        sys.stdout = sys.stderr if sys.stderr is not None else open(os.devnull, "w", encoding="utf-8")
        server = MCPServer(db_path=db_path, data_dir=data_dir)
        while True:
            try:
                message, framing = _read_mcp_message(in_stream)
            except json.JSONDecodeError as exc:
                _write_mcp_message(
                    out_stream,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    },
                    "ndjson",
                )
                continue
            if message is None:
                break
            response = server.handle_request(message)
            if response is not None:
                _write_mcp_message(out_stream, response, framing)
    finally:
        sys.stdout = orig_stdout
    return 0


if __name__ == "__main__":
    raise SystemExit(run_mcp_server())
