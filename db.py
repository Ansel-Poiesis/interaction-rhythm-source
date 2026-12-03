"""SQLite 数据库层"""
import statistics
import sqlite3
import threading
import random
import json
from bisect import bisect_right
from collections import Counter
from pathlib import Path
from datetime import datetime, time, timedelta

from config import (
    APP_NAME,
    COLLECTOR_STATES_RETENTION_DAYS,
    DATA_SCHEMA_VERSION,
    DETAIL_ROLLUP_DAYS,
)
from interaction_rhythm.metrics import (
    METRIC_REGISTRY,
    METRIC_VERSION,
    coverage_result,
    personal_reference_summary,
)
from interaction_rhythm.observations import COLLECTOR_VERSION, InteractionBucket, local_now

SCHEMA = """
CREATE TABLE IF NOT EXISTS keystrokes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS mouse_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS app_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    app TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    path TEXT NOT NULL DEFAULT '',
    start TEXT NOT NULL,
    end TEXT
);
CREATE TABLE IF NOT EXISTS app_paths (
    app TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    updated TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS app_interactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    app TEXT NOT NULL,
    path TEXT NOT NULL DEFAULT '',
    keyboard INTEGER NOT NULL DEFAULT 0,
    mouse INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS daily_totals (
    date TEXT PRIMARY KEY,
    keyboard INTEGER NOT NULL DEFAULT 0,
    mouse INTEGER NOT NULL DEFAULT 0,
    responses INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS insight_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    generated_at TEXT NOT NULL,
    responses INTEGER NOT NULL DEFAULT 0,
    active_seconds INTEGER NOT NULL DEFAULT 0,
    top_app TEXT NOT NULL DEFAULT '',
    peak_hour INTEGER,
    summary TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS legacy_imports (
    source TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL DEFAULT '',
    imported_at TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS foreground_entities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    process_name TEXT NOT NULL,
    executable_path TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(process_name, executable_path)
);
CREATE TABLE IF NOT EXISTS foreground_intervals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id INTEGER,
    process_name TEXT NOT NULL,
    executable_path TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL,
    collector_version TEXT NOT NULL,
    health_state TEXT NOT NULL DEFAULT 'running',
    FOREIGN KEY(entity_id) REFERENCES foreground_entities(id)
);
CREATE TABLE IF NOT EXISTS interaction_buckets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL,
    process_name TEXT NOT NULL,
    executable_path TEXT NOT NULL DEFAULT '',
    keyboard_down_count INTEGER NOT NULL DEFAULT 0,
    mouse_button_count INTEGER NOT NULL DEFAULT 0,
    scroll_event_count INTEGER NOT NULL DEFAULT 0,
    collector_version TEXT NOT NULL,
    health_state TEXT NOT NULL DEFAULT 'running'
);
CREATE TABLE IF NOT EXISTS observation_segments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    component TEXT NOT NULL,
    state TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    collector_version TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS collector_states (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    component TEXT NOT NULL,
    state TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    collector_version TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS user_annotations (
    id TEXT PRIMARY KEY,
    interval_start TEXT NOT NULL,
    interval_end TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    local_only INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    deleted_at TEXT
);
CREATE TABLE IF NOT EXISTS agent_corrections (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    observation_id TEXT NOT NULL,
    end_date TEXT NOT NULL,
    purpose_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    original_text TEXT NOT NULL DEFAULT '',
    corrected_text TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL DEFAULT '',
    evidence_hash TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS app_labels (
    app TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS metric_cache (
    cache_key TEXT PRIMARY KEY,
    metric_id TEXT NOT NULL,
    metric_version TEXT NOT NULL,
    window_start TEXT NOT NULL,
    window_end TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_key_ts ON keystrokes(ts);
CREATE INDEX IF NOT EXISTS idx_mouse_ts ON mouse_events(ts);
CREATE INDEX IF NOT EXISTS idx_app_start ON app_usage(start);
CREATE INDEX IF NOT EXISTS idx_app_usage_end_start ON app_usage(end, start);
CREATE INDEX IF NOT EXISTS idx_app_name ON app_usage(app);
CREATE INDEX IF NOT EXISTS idx_interact_ts ON app_interactions(ts);
CREATE INDEX IF NOT EXISTS idx_interact_app ON app_interactions(app);
CREATE INDEX IF NOT EXISTS idx_insight_generated ON insight_history(generated_at);
CREATE INDEX IF NOT EXISTS idx_bucket_started ON interaction_buckets(started_at);
CREATE INDEX IF NOT EXISTS idx_bucket_process ON interaction_buckets(process_name);
CREATE INDEX IF NOT EXISTS idx_foreground_started ON foreground_intervals(started_at);
CREATE INDEX IF NOT EXISTS idx_fg_ended_started ON foreground_intervals(ended_at, started_at, health_state);
CREATE INDEX IF NOT EXISTS idx_observation_started ON observation_segments(started_at);
CREATE INDEX IF NOT EXISTS idx_obs_comp_ended_started ON observation_segments(component, ended_at, started_at, state);
CREATE INDEX IF NOT EXISTS idx_collector_observed ON collector_states(observed_at);
CREATE INDEX IF NOT EXISTS idx_agent_corrections_lookup ON agent_corrections(end_date, purpose_id);
"""


class DB:
    def __init__(self, path: Path, *, read_only: bool = False):
        self._path = Path(path)
        self._read_only = bool(read_only)
        self._local = threading.local()
        self._connections = set()
        self._connections_lock = threading.Lock()
        self._closed = False
        self._app_paths_cache: dict[str, str] = {}
        if self._read_only:
            conn = self._open_readonly_connection()
            try:
                self._check_schema_version_compatible(conn)
            except Exception:
                conn.close()
                raise
        else:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self._path), check_same_thread=False)
            try:
                self._configure_connection(conn)
                self._check_schema_version_compatible(conn)
                conn.executescript(SCHEMA)
                self._migrate(conn)
                conn.commit()
                # WAL is a persistent file setting. SQLite cannot switch modes
                # inside the migration transaction or while readers race to open it.
                conn.execute("PRAGMA journal_mode=WAL").fetchone()
            except Exception:
                conn.close()
                raise
        self._local.conn = conn
        self._connections.add(conn)

    def _open_readonly_connection(self) -> sqlite3.Connection:
        uri = f"file:{self._path.resolve().as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA temp_store=MEMORY")
        return conn

    @staticmethod
    def _configure_connection(conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")

    @staticmethod
    def _check_schema_version_compatible(conn: sqlite3.Connection) -> None:
        """在执行任何 DDL 前只读检查已有 schema_version，拒绝打开高于当前版本的数据库。"""
        has_meta = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_meta'"
        ).fetchone()
        if not has_meta:
            return
        row = conn.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()
        if not row or row[0] is None:
            return
        try:
            existing_version = int(str(row[0]).strip())
        except ValueError:
            return
        if existing_version > DATA_SCHEMA_VERSION:
            raise RuntimeError(
                f"数据库版本 v{existing_version} 高于当前程序支持的 v{DATA_SCHEMA_VERSION}，请升级程序后再打开。"
            )

    @property
    def path(self) -> Path:
        """数据库文件位置（只读；配套数据文件应放在同目录）。"""
        return self._path

    def _migrate(self, conn: sqlite3.Connection):
        cols = {row[1] for row in conn.execute("PRAGMA table_info(app_usage)").fetchall()}
        if "path" not in cols:
            conn.execute("ALTER TABLE app_usage ADD COLUMN path TEXT NOT NULL DEFAULT ''")
        path_cols = {row[1] for row in conn.execute("PRAGMA table_info(app_paths)").fetchall()}
        if "updated" not in path_cols:
            conn.execute("ALTER TABLE app_paths ADD COLUMN updated TEXT NOT NULL DEFAULT ''")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS legacy_imports ("
            "source TEXT PRIMARY KEY, "
            "fingerprint TEXT NOT NULL DEFAULT '', "
            "imported_at TEXT NOT NULL, "
            "summary TEXT NOT NULL DEFAULT '')"
        )
        now = datetime.now().isoformat(timespec="seconds")
        for key, value in (
            ("schema_version", "2"),
            ("collector_version", COLLECTOR_VERSION),
            ("metric_version", METRIC_VERSION),
            ("agent_corrections_schema_version", "1"),
        ):
            conn.execute(
                "INSERT INTO schema_meta(key,value,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, value, now),
            )

    def _table_exists(self, conn: sqlite3.Connection, table: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        return bool(row)

    def _table_columns(self, conn: sqlite3.Connection, table: str) -> set[str]:
        if not self._table_exists(conn, table):
            return set()
        return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}

    def _source_fingerprint(self, path: Path) -> str:
        stat = path.stat()
        return f"{stat.st_size}:{stat.st_mtime_ns}"

    def _legacy_already_imported(self, source: str, fingerprint: str) -> bool:
        row = self._conn.execute(
            "SELECT fingerprint FROM legacy_imports WHERE source=?",
            (source,),
        ).fetchone()
        return bool(row and row[0] == fingerprint)

    def _mark_legacy_imported(self, source: str, fingerprint: str, summary: dict):
        self._conn.execute(
            "INSERT OR REPLACE INTO legacy_imports(source,fingerprint,imported_at,summary) VALUES(?,?,?,?)",
            (
                source,
                fingerprint,
                datetime.now().isoformat(timespec="seconds"),
                json.dumps(summary, ensure_ascii=False, sort_keys=True),
            ),
        )

    def _row_exists(self, table: str, fields: list[str], values: list) -> bool:
        clause = " AND ".join([f"{field} IS ?" for field in fields])
        row = self._conn.execute(
            f"SELECT 1 FROM {table} WHERE {clause} LIMIT 1",
            values,
        ).fetchone()
        return bool(row)

    def _insert_missing(self, table: str, row: dict, fields: list[str], keys: list[str]) -> bool:
        values = [row.get(field) for field in fields]
        key_values = [row.get(field) for field in keys]
        if self._row_exists(table, keys, key_values):
            return False
        placeholders = ",".join(["?"] * len(fields))
        self._conn.execute(
            f"INSERT INTO {table}({','.join(fields)}) VALUES({placeholders})",
            values,
        )
        return True

    def _import_rows(self, src: sqlite3.Connection, table: str, fields: list[str], keys: list[str]) -> int:
        columns = self._table_columns(src, table)
        if not columns:
            return 0
        available = [field for field in fields if field in columns]
        if not available:
            return 0
        inserted = 0
        for raw in src.execute(f"SELECT {','.join(available)} FROM {table}"):
            row = {field: raw[field] for field in available}
            for field in fields:
                row.setdefault(field, "")
            if self._insert_missing(table, row, fields, keys):
                inserted += 1
        return inserted

    def _import_app_paths(self, src: sqlite3.Connection) -> int:
        columns = self._table_columns(src, "app_paths")
        if not {"app", "path"}.issubset(columns):
            return 0
        select_fields = ["app", "path"] + (["updated"] if "updated" in columns else [])
        inserted_or_updated = 0
        for raw in src.execute(f"SELECT {','.join(select_fields)} FROM app_paths"):
            app = (raw["app"] or "").strip()
            path = (raw["path"] or "").strip()
            updated = raw["updated"] if "updated" in raw.keys() else ""
            if not app or not path:
                continue
            current = self._conn.execute(
                "SELECT path, updated FROM app_paths WHERE app=?",
                (app,),
            ).fetchone()
            if not current or not current[0] or (updated and updated > (current[1] or "")):
                self._conn.execute(
                    "INSERT OR REPLACE INTO app_paths(app,path,updated) VALUES(?,?,?)",
                    (app, path, updated or datetime.now().isoformat(timespec="seconds")),
                )
                inserted_or_updated += 1
        return inserted_or_updated

    def import_legacy_database(self, source_path: Path) -> dict:
        source_path = Path(source_path)
        source = str(source_path.resolve())
        current = str(self._path.resolve())
        if source == current or not source_path.exists() or source_path.stat().st_size <= 0:
            return {"source": source, "skipped": True, "reason": "same_or_missing"}

        fingerprint = self._source_fingerprint(source_path)
        if self._legacy_already_imported(source, fingerprint):
            return {"source": source, "skipped": True, "reason": "already_imported"}

        summary = {
            "source": source,
            "keystrokes": 0,
            "mouse_events": 0,
            "app_usage": 0,
            "app_paths": 0,
            "app_interactions": 0,
            "insight_history": 0,
        }
        try:
            src = sqlite3.connect(f"file:{source_path.as_posix()}?mode=ro", uri=True)
            src.row_factory = sqlite3.Row
            try:
                summary["keystrokes"] = self._import_rows(
                    src,
                    "keystrokes",
                    ["ts", "count"],
                    ["ts", "count"],
                )
                summary["mouse_events"] = self._import_rows(
                    src,
                    "mouse_events",
                    ["ts", "count"],
                    ["ts", "count"],
                )
                summary["app_usage"] = self._import_rows(
                    src,
                    "app_usage",
                    ["app", "title", "path", "start", "end"],
                    ["app", "title", "path", "start", "end"],
                )
                summary["app_paths"] = self._import_app_paths(src)
                summary["app_interactions"] = self._import_rows(
                    src,
                    "app_interactions",
                    ["ts", "app", "path", "keyboard", "mouse"],
                    ["ts", "app", "path", "keyboard", "mouse"],
                )
                summary["insight_history"] = self._import_rows(
                    src,
                    "insight_history",
                    ["generated_at", "responses", "active_seconds", "top_app", "peak_hour", "summary"],
                    ["generated_at", "summary"],
                )
            finally:
                src.close()
        except sqlite3.DatabaseError as exc:
            summary["error"] = str(exc)
        self._mark_legacy_imported(source, fingerprint, summary)
        self._conn.commit()
        return summary

    def import_legacy_databases(self, sources: list[Path]) -> list[dict]:
        results = []
        seen = set()
        for source in sources:
            try:
                resolved = str(Path(source).resolve())
            except OSError:
                continue
            if resolved in seen:
                continue
            seen.add(resolved)
            results.append(self.import_legacy_database(Path(resolved)))
        return results

    @property
    def _conn(self) -> sqlite3.Connection:
        if not hasattr(self._local, "conn"):
            if self._closed:
                raise RuntimeError("database is closed")
            if self._read_only:
                c = self._open_readonly_connection()
            else:
                c = sqlite3.connect(str(self._path), check_same_thread=False)
                self._configure_connection(c)
            self._local.conn = c
            with self._connections_lock:
                if self._closed:
                    c.close()
                    del self._local.conn
                    raise RuntimeError("database is closed")
                self._connections.add(c)
        return self._local.conn

    def close(self):
        with self._connections_lock:
            self._closed = True
            connections = list(self._connections)
            self._connections.clear()
        for connection in connections:
            try:
                connection.close()
            except sqlite3.Error:
                pass
        self._app_paths_cache.clear()
        if hasattr(self._local, "conn"):
            del self._local.conn

    def suspend_for_restore(self):
        """热恢复前刷盘并关闭全部活动 SQLite 连接，避免 Windows 文件锁或 WAL 残片冲突。"""
        try:
            if not self._closed:
                self.checkpoint()
        except sqlite3.Error:
            pass
        self.close()

    def resume_after_restore(self):
        """热恢复完成后重新开放数据库连接并校验 schema 兼容性。"""
        with self._connections_lock:
            self._closed = False
        conn = self._conn
        self._check_schema_version_compatible(conn)
        conn.execute("PRAGMA journal_mode=WAL").fetchone()

    def close_thread_connection(self):
        connection = getattr(self._local, "conn", None)
        if connection is None:
            return
        with self._connections_lock:
            self._connections.discard(connection)
        try:
            connection.close()
        except sqlite3.Error:
            pass
        del self._local.conn

    def checkpoint(self):
        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self._conn.commit()

    def _remember_app_path(self, app: str, path: str):
        if not app or not path:
            return
        if self._app_paths_cache.get(app) == path:
            return
        self._conn.execute(
            "INSERT OR REPLACE INTO app_paths(app,path,updated) VALUES(?,?,?)",
            (app, path, datetime.now().isoformat(timespec="seconds")),
        )
        self._app_paths_cache[app] = path

    def _add_app_interaction(self, ts: str, app: str, path: str = "", keyboard: int = 0, mouse: int = 0):
        app = (app or "").strip()
        if not app or app == "unknown" or (keyboard <= 0 and mouse <= 0):
            return
        self._remember_app_path(app, path or "")
        # 路径已规范沉淀在 app_paths，高频明细行不再重复写入 60B+ 绝对路径文本。
        self._conn.execute(
            "INSERT INTO app_interactions(ts,app,path,keyboard,mouse) VALUES(?,?,?,?,?)",
            (ts, app, "", max(0, int(keyboard or 0)), max(0, int(mouse or 0))),
        )

    @staticmethod
    def _iso(value, timespec: str = "seconds") -> str:
        if isinstance(value, datetime):
            parsed = value
        else:
            raw = str(value or "")
            if not raw:
                return ""
            try:
                parsed = datetime.fromisoformat(raw)
            except ValueError:
                return raw
        if parsed.tzinfo is None:
            parsed = parsed.astimezone()
        return parsed.isoformat(timespec=timespec)

    @classmethod
    def _foreground_iso(cls, value) -> str:
        return cls._iso(value, timespec="microseconds")

    def _insert_interaction_bucket(self, bucket: InteractionBucket):
        started = self._iso(bucket.started_at)
        ended = self._iso(bucket.ended_at)
        app = (bucket.app or "unknown").strip() or "unknown"
        path = bucket.path or ""
        keyboard = max(0, int(bucket.keyboard_down_count or 0))
        buttons = max(0, int(bucket.mouse_button_count or 0))
        scroll = max(0, int(bucket.scroll_event_count or 0))
        if app and app != "unknown" and path:
            self._remember_app_path(app, path)
        self._conn.execute(
            "INSERT INTO interaction_buckets("
            "started_at,ended_at,process_name,executable_path,"
            "keyboard_down_count,mouse_button_count,scroll_event_count,"
            "collector_version,health_state) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                started,
                ended,
                app,
                "",
                keyboard,
                buttons,
                scroll,
                bucket.collector_version or COLLECTOR_VERSION,
                bucket.health_state or "unknown",
            ),
        )
        if keyboard:
            self._conn.execute(
                "INSERT INTO keystrokes(ts,count) VALUES(?,?)",
                (started, keyboard),
            )
        legacy_mouse = buttons + scroll
        if legacy_mouse:
            self._conn.execute(
                "INSERT INTO mouse_events(ts,count) VALUES(?,?)",
                (started, legacy_mouse),
            )
        self._add_app_interaction(
            started,
            app,
            path,
            keyboard=keyboard,
            mouse=legacy_mouse,
        )

    def add_interaction_bucket(self, bucket: InteractionBucket):
        try:
            self._insert_interaction_bucket(bucket)
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def add_interaction_buckets(self, buckets: list[InteractionBucket]):
        rows = list(buckets or [])
        if not rows:
            return
        try:
            for bucket in rows:
                self._insert_interaction_bucket(bucket)
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def add_keystrokes(self, count: int, app: str = "", path: str = ""):
        started = local_now().replace(microsecond=0)
        self.add_interaction_bucket(InteractionBucket(
            started_at=started,
            ended_at=started + timedelta(seconds=1),
            app=app or "unknown",
            path=path,
            keyboard_down_count=count,
        ))

    def add_mouse_events(self, count: int, app: str = "", path: str = ""):
        started = local_now().replace(microsecond=0)
        self.add_interaction_bucket(InteractionBucket(
            started_at=started,
            ended_at=started + timedelta(seconds=1),
            app=app or "unknown",
            path=path,
            mouse_button_count=count,
        ))

    def add_session(
        self,
        app: str,
        title: str,
        start: str,
        end: str,
        path: str = "",
        health_state: str = "running",
    ):
        if app and path:
            self._remember_app_path(app, path)
        self._conn.execute(
            "INSERT INTO app_usage(app,title,start,end,path) VALUES(?,?,?,?,?)",
            (app, "", start, end, ""),
        )
        self._add_foreground_interval(app, path, start, end, health_state)
        self._conn.commit()

    def _foreground_entity_id(self, app: str, path: str, now: str) -> int:
        app = (app or "unknown").strip() or "unknown"
        path = path or ""
        self._conn.execute(
            "INSERT INTO foreground_entities(process_name,executable_path,created_at,updated_at) "
            "VALUES(?,?,?,?) ON CONFLICT(process_name,executable_path) "
            "DO UPDATE SET updated_at=excluded.updated_at",
            (app, path, now, now),
        )
        row = self._conn.execute(
            "SELECT id FROM foreground_entities WHERE process_name=? AND executable_path=?",
            (app, path),
        ).fetchone()
        return int(row[0])

    def _add_foreground_interval(
        self,
        app: str,
        path: str,
        start,
        end,
        health_state: str = "running",
    ) -> None:
        start_iso = self._foreground_iso(start)
        end_iso = self._foreground_iso(end)
        if not start_iso or not end_iso or end_iso <= start_iso:
            return
        app = (app or "unknown").strip() or "unknown"
        path = path or ""
        entity_id = self._foreground_entity_id(app, path, end_iso)
        self._conn.execute(
            "INSERT INTO foreground_intervals("
            "entity_id,process_name,executable_path,started_at,ended_at,collector_version,health_state"
            ") VALUES(?,?,?,?,?,?,?)",
            (entity_id, app, "", start_iso, end_iso, COLLECTOR_VERSION, health_state),
        )

    def add_foreground_interval(
        self,
        app: str,
        path: str,
        start,
        end,
        health_state: str = "running",
    ) -> None:
        self._add_foreground_interval(app, path, start, end, health_state)
        if app and path:
            self._remember_app_path(app, path)
        self._conn.commit()

    @staticmethod
    def _segments_contiguous(
        prev_started: str,
        prev_ended: str,
        next_started: str,
        next_ended: str = "",
    ) -> bool:
        """同日同时区且前后无缝衔接（不跨零点、不桥接真实空洞）视为可原地续写。"""
        if prev_started[:10] != next_started[:10]:
            return False
        if prev_ended[:10] != prev_started[:10]:
            return False
        if next_ended and next_ended[:10] != next_started[:10]:
            return False
        if prev_started[19:] != next_started[19:]:
            return False
        if prev_ended == next_started:
            return True
        try:
            prev_dt = datetime.fromisoformat(prev_ended)
            next_dt = datetime.fromisoformat(next_started)
            gap = (next_dt - prev_dt).total_seconds()
            return -1.0 <= gap <= 0.0
        except ValueError:
            return False

    def add_observation_segment(
        self,
        component: str,
        state: str,
        start,
        end,
        detail: str = "",
    ) -> None:
        start_iso = self._iso(start)
        end_iso = self._iso(end)
        if not start_iso or not end_iso or end_iso <= start_iso:
            return
        comp = component or "collector"
        st = state or "unknown"
        det = detail or ""
        last = self._conn.execute(
            "SELECT id, state, started_at, ended_at, detail, collector_version "
            "FROM observation_segments WHERE component=? ORDER BY id DESC LIMIT 1",
            (comp,),
        ).fetchone()
        if (
            last
            and last[1] == st
            and last[4] == det
            and last[5] == COLLECTOR_VERSION
            and self._segments_contiguous(last[2], last[3], start_iso, end_iso)
        ):
            if end_iso > last[3]:
                self._conn.execute(
                    "UPDATE observation_segments SET ended_at=? WHERE id=?",
                    (end_iso, last[0]),
                )
                self._conn.commit()
            return
        self._conn.execute(
            "INSERT INTO observation_segments("
            "component,state,started_at,ended_at,detail,collector_version"
            ") VALUES(?,?,?,?,?,?)",
            (comp, st, start_iso, end_iso, det, COLLECTOR_VERSION),
        )
        self._conn.commit()

    def record_collector_state(
        self,
        component: str,
        state: str,
        observed_at=None,
        detail: str = "",
    ) -> None:
        observed = self._iso(observed_at or local_now())
        comp = component or "collector"
        st = state or "unknown"
        det = detail or ""
        last = self._conn.execute(
            "SELECT id, state, observed_at, detail, collector_version "
            "FROM collector_states WHERE component=? ORDER BY id DESC LIMIT 1",
            (comp,),
        ).fetchone()
        if (
            last
            and last[1] == st
            and last[3] == det
            and last[4] == COLLECTOR_VERSION
            and observed >= last[2]
        ):
            self._conn.execute(
                "UPDATE collector_states SET observed_at=? WHERE id=?",
                (observed, last[0]),
            )
            self._conn.commit()
            return
        self._conn.execute(
            "INSERT INTO collector_states(component,state,observed_at,detail,collector_version) "
            "VALUES(?,?,?,?,?)",
            (comp, st, observed, det, COLLECTOR_VERSION),
        )
        self._conn.commit()

    def collector_status_summary(self) -> dict:
        """供同机新实例判断「已有实例是否仍在采集」。

        返回最近一次采集器状态与最近活动时间（前台区间/键鼠/交互桶的最新
        时间戳）。旧版实例没有 /api/internal/status 端点时，新实例可读自己
        数据目录的该摘要做回退判断。
        """
        result = {
            "collector_state": "unknown",
            "state_at": None,
            "last_activity": None,
            "now": None,
        }
        try:
            row = self._conn.execute(
                "SELECT state, observed_at FROM collector_states "
                "WHERE component='system' ORDER BY observed_at DESC LIMIT 1"
            ).fetchone()
            if row:
                result["collector_state"] = row[0]
                result["state_at"] = row[1]
        except Exception:
            pass
        try:
            # 将 MAX() 下推至每个子查询，每张表仅读对应时间索引最右叶节点（O(log N)）。
            row = self._conn.execute(
                "SELECT MAX(t) FROM ("
                "  SELECT MAX(started_at) AS t FROM foreground_intervals "
                "  UNION ALL SELECT MAX(ts) FROM keystrokes "
                "  UNION ALL SELECT MAX(ts) FROM mouse_events "
                "  UNION ALL SELECT MAX(started_at) FROM interaction_buckets"
                ")"
            ).fetchone()
            if row and row[0]:
                result["last_activity"] = row[0]
        except Exception:
            pass
        try:
            result["now"] = datetime.now().isoformat(timespec="seconds")
        except Exception:
            pass
        return result

    def remember_app_paths(self, paths: dict[str, str]):
        rows = [
            (app, path)
            for app, path in (paths or {}).items()
            if app and path and self._app_paths_cache.get(app) != path
        ]
        if not rows:
            return
        updated = datetime.now().isoformat(timespec="seconds")
        self._conn.executemany(
            "INSERT OR REPLACE INTO app_paths(app,path,updated) VALUES(?,?,?)",
            [(app, path, updated) for app, path in rows],
        )
        self._conn.commit()
        for app, path in rows:
            self._app_paths_cache[app] = path

    def delete_historical_window_titles(self) -> int:
        cursor = self._conn.execute(
            "UPDATE app_usage SET title='' WHERE title<>''"
        )
        self._conn.commit()
        return max(0, int(cursor.rowcount or 0))

    def backfill_hourly_counts(self):
        """预留：如需从原始记录回填逐小时汇总，可在此实现。"""
        return None

    def _sum_table_today(self, table: str, today: str) -> int:
        row = self._conn.execute(
            f"SELECT COALESCE(SUM(count),0) FROM {table} WHERE ts>=?",
            (today,),
        ).fetchone()
        return int(row[0] or 0)

    def _clipped_seconds(
        self,
        table: str,
        start_column: str,
        end_column: str,
        start_iso: str,
        end_iso: str,
        where: str = "",
        params: tuple = (),
    ) -> float:
        clause = f" AND ({where})" if where else ""
        row = self._conn.execute(
            f"SELECT COALESCE(SUM(MAX(0, ("
            f"MIN(julianday({end_column}), julianday(?)) "
            f"- MAX(julianday({start_column}), julianday(?))"
            f") * 86400)), 0) FROM {table} "
            f"WHERE {start_column} < ? AND {end_column} > ?{clause}",
            (end_iso, start_iso, end_iso, start_iso, *params),
        ).fetchone()
        return float(row[0] or 0)

    @staticmethod
    def _day_range_bounds(date: str) -> tuple[str, str] | None:
        if not date or len(date) != 10:
            return None
        try:
            start = datetime.strptime(date, "%Y-%m-%d").date()
        except ValueError:
            return None
        return date, (start + timedelta(days=1)).strftime("%Y-%m-%d")

    def _prefer_end_index(self, table: str, start_col: str, end_col: str, target_date: str) -> bool:
        """Choose end-index for recent dates and start-index for early dates in O(1)."""
        row = self._conn.execute(
            f"SELECT (SELECT MIN({start_col}) FROM {table}), (SELECT MAX({end_col}) FROM {table})"
        ).fetchone()
        if not row or not row[0] or not row[1]:
            return True
        lo, hi = str(row[0])[:10], str(row[1])[:10]
        target = str(target_date)[:10]
        if target >= hi:
            return True
        if target <= lo:
            return False
        try:
            lo_ord = datetime.strptime(lo, "%Y-%m-%d").toordinal()
            hi_ord = datetime.strptime(hi, "%Y-%m-%d").toordinal()
            target_ord = datetime.strptime(target, "%Y-%m-%d").toordinal()
        except ValueError:
            return True
        return (hi_ord - target_ord) <= (target_ord - lo_ord)

    _LOCK_PROCESSES_SQL = "('lockapp.exe', 'logonui.exe')"

    def _app_usage_for_day(
        self,
        date: str,
        now: str,
        *,
        include_title: bool,
        limit: int | None = None,
    ) -> list[tuple]:
        bounds = self._day_range_bounds(date)
        if bounds is not None:
            day_start = f"{bounds[0]}T00:00:00"
            day_end = f"{bounds[1]}T00:00:00"
        else:
            day_start = f"{date}T00:00:00"
            day_end = f"{date}T23:59:59"
        now_local = str(now or "")[:19] or day_end
        use_end = self._prefer_end_index("app_usage", "start", "end", date)
        start_expr = "+start" if use_end else "start"
        end_expr = "end" if use_end else "+end"
        title_col = "MAX(au.title) AS title, " if include_title else ""
        limit_clause = f" LIMIT {int(limit)}" if limit is not None else ""
        # 使用 substr(..., 1, 19) 统一到本地墙钟秒口径，彻底消除跨零点时带 +08:00 行与无时区边界相减产生的 ±8h 漂移；
        # 同时排除 Windows 锁屏壳进程（LockApp.exe / LogonUI.exe），不修改历史原始行。
        rows = self._conn.execute(
            "WITH matched AS ("
            f"  SELECT app, title, path, start, end FROM app_usage "
            f"  WHERE {start_expr} < ? AND {end_expr} > ? AND LOWER(app) NOT IN {self._LOCK_PROCESSES_SQL} "
            "  UNION ALL "
            f"  SELECT app, title, path, start, end FROM app_usage "
            f"  WHERE start < ? AND end IS NULL AND ? > ? AND LOWER(app) NOT IN {self._LOCK_PROCESSES_SQL}"
            ") "
            f"SELECT au.app, "
            "  SUM(MAX(0.0, (julianday(MIN(substr(COALESCE(au.end, ?), 1, 19), ?)) "
            "     - julianday(MAX(substr(au.start, 1, 19), ?))) * 86400)) AS dur_s, "
            f"  {title_col}"
            "  COALESCE(NULLIF(MAX(au.path), ''), MAX(ap.path), '') AS path "
            "FROM matched au LEFT JOIN app_paths ap ON ap.app=au.app "
            f"GROUP BY au.app HAVING dur_s > 0 ORDER BY dur_s DESC, au.app ASC{limit_clause}",
            (day_end, day_start, day_end, now_local, day_start, now_local, day_end, day_start),
        ).fetchall()
        if rows:
            return rows
        # 回退到 v2 规范表 foreground_intervals（仅当旧表 app_usage 当日无行时启用）
        fg_use_end = self._prefer_end_index("foreground_intervals", "started_at", "ended_at", date)
        fg_start_expr = "+started_at" if fg_use_end else "started_at"
        fg_end_expr = "ended_at" if fg_use_end else "+ended_at"
        pad_start = (datetime.fromisoformat(day_start[:10]) - timedelta(days=1)).strftime("%Y-%m-%d")
        pad_end = (datetime.fromisoformat(day_end[:10]) + timedelta(days=1)).strftime("%Y-%m-%d")
        fg_title_col = "'' AS title, " if include_title else ""
        return self._conn.execute(
            "SELECT fi.process_name AS app, "
            "  SUM(MAX(0.0, (julianday(MIN(substr(fi.ended_at, 1, 19), ?)) "
            "     - julianday(MAX(substr(fi.started_at, 1, 19), ?))) * 86400)) AS dur_s, "
            f"  {fg_title_col}"
            "  COALESCE(MAX(ap.path), '') AS path "
            "FROM foreground_intervals fi LEFT JOIN app_paths ap ON ap.app=fi.process_name "
            f"WHERE fi.health_state='running' AND LOWER(fi.process_name) NOT IN {self._LOCK_PROCESSES_SQL} "
            f"  AND {fg_start_expr} < ? AND {fg_end_expr} > ? "
            f"GROUP BY fi.process_name HAVING dur_s > 0 ORDER BY dur_s DESC, fi.process_name ASC{limit_clause}",
            (day_end, day_start, pad_end, pad_start),
        ).fetchall()

    def day_metrics(self, date: str) -> dict:
        date = date or datetime.now().strftime("%Y-%m-%d")
        start_dt = datetime.fromisoformat(date).replace(tzinfo=local_now().tzinfo)
        end_dt = start_dt + timedelta(days=1)
        start_iso = start_dt.isoformat(timespec="seconds")
        end_iso = end_dt.isoformat(timespec="seconds")
        pad_start = (start_dt - timedelta(days=2)).strftime("%Y-%m-%d")
        pad_end = (end_dt + timedelta(days=2)).strftime("%Y-%m-%d")

        event_row = self._conn.execute(
            "SELECT COALESCE(SUM(keyboard_down_count),0), "
            "COALESCE(SUM(mouse_button_count),0), "
            "COALESCE(SUM(scroll_event_count),0), "
            "COUNT(*) "
            "FROM interaction_buckets WHERE started_at>=? AND started_at<?",
            (start_iso, end_iso),
        ).fetchone()
        keyboard, buttons, scroll, bucket_count = (int(value or 0) for value in event_row)

        fg_use_end = self._prefer_end_index("foreground_intervals", "started_at", "ended_at", date)
        fg_start_expr = "+started_at" if fg_use_end else "started_at"
        fg_end_expr = "ended_at" if fg_use_end else "+ended_at"
        fg_row = self._conn.execute(
            "SELECT "
            "  COALESCE(SUM(CASE "
            "    WHEN health_state='running' AND started_at < ? AND ended_at > ? "
            f"    AND LOWER(process_name) NOT IN {self._LOCK_PROCESSES_SQL} "
            "    THEN MAX(0, (MIN(julianday(ended_at), julianday(?)) - MAX(julianday(started_at), julianday(?))) * 86400) "
            "    ELSE 0 END), 0), "
            "  COALESCE(SUM(CASE "
            "    WHEN julianday(started_at) < julianday(?) AND julianday(ended_at) > julianday(?) "
            f"    AND LOWER(process_name) NOT IN {self._LOCK_PROCESSES_SQL} "
            "    THEN 1 ELSE 0 END), 0) "
            "FROM foreground_intervals "
            f"WHERE {fg_start_expr} < ? AND {fg_end_expr} > ?",
            (end_iso, start_iso, end_iso, start_iso, end_iso, start_iso, pad_end, pad_start),
        ).fetchone()
        foreground_seconds = float(fg_row[0] or 0)
        foreground_count = int(fg_row[1] or 0)

        obs_row = self._conn.execute(
            "SELECT "
            "  COALESCE(SUM(CASE WHEN state IN ('running','degraded','unknown') "
            "    THEN MAX(0, (MIN(julianday(ended_at), julianday(?)) - MAX(julianday(started_at), julianday(?))) * 86400) "
            "    ELSE 0 END), 0), "
            "  COALESCE(SUM(CASE WHEN state='running' "
            "    THEN MAX(0, (MIN(julianday(ended_at), julianday(?)) - MAX(julianday(started_at), julianday(?))) * 86400) "
            "    ELSE 0 END), 0), "
            "  COALESCE(SUM(CASE WHEN state IN ('degraded','unknown') "
            "    THEN MAX(0, (MIN(julianday(ended_at), julianday(?)) - MAX(julianday(started_at), julianday(?))) * 86400) "
            "    ELSE 0 END), 0), "
            "  MIN(started_at), MAX(ended_at) "
            "FROM observation_segments "
            "WHERE component='collector' AND started_at < ? AND ended_at > ?",
            (end_iso, start_iso, end_iso, start_iso, end_iso, start_iso, end_iso, start_iso),
        ).fetchone()
        expected_seconds = float(obs_row[0] or 0)
        healthy_seconds = float(obs_row[1] or 0)
        unknown_seconds = float(obs_row[2] or 0)
        first_observed, last_observed = obs_row[3], obs_row[4]
        coverage = coverage_result(expected_seconds, healthy_seconds, unknown_seconds)
        coverage.update({
            "first_observed_at": first_observed,
            "last_observed_at": last_observed,
            "metric_ids": ["IR-HLT-001", "IR-HLT-002", "IR-HLT-003", "IR-HLT-004"],
        })
        return {
            "date": date,
            "metric_version": METRIC_VERSION,
            "collector_version": COLLECTOR_VERSION,
            "events": {
                "keyboard_down_count": keyboard,
                "mouse_button_count": buttons,
                "scroll_event_count": scroll,
                "input_event_count": keyboard + buttons + scroll,
                "split_available": bool(bucket_count),
                "metric_ids": ["IR-EVT-001", "IR-EVT-002", "IR-EVT-003", "IR-EVT-004"],
            },
            "foreground_seconds": round(foreground_seconds),
            "foreground_available": bool(foreground_count),
            "foreground_metric_id": "IR-FG-001",
            "coverage": coverage,
            "registry": {
                metric_id: METRIC_REGISTRY[metric_id].as_dict()
                for metric_id in (
                    "IR-EVT-001", "IR-EVT-002", "IR-EVT-003", "IR-EVT-004",
                    "IR-FG-001", "IR-HLT-001", "IR-HLT-002", "IR-HLT-003", "IR-HLT-004",
                    "IR-DER-001", "IR-DER-002", "IR-DER-003", "IR-DER-004",
                    "IR-SES-001", "IR-SES-002", "IR-SES-003",
                    "IR-BAS-001", "IR-BAS-002", "IR-BAS-003",
                )
            },
        }

    def save_agent_correction(
        self,
        *,
        observation_id: str,
        end_date: str,
        purpose_id: str,
        kind: str,
        original_text: str = "",
        corrected_text: str = "",
        label: str = "",
        evidence_hash: str = "",
    ) -> dict:
        now = datetime.now().isoformat(timespec="seconds")
        cursor = self._conn.execute(
            "INSERT INTO agent_corrections("
            "observation_id,end_date,purpose_id,kind,original_text,"
            "corrected_text,label,evidence_hash,created_at,updated_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                str(observation_id or "").strip(),
                str(end_date or "").strip(),
                str(purpose_id or "").strip(),
                str(kind or "").strip(),
                str(original_text or "").strip(),
                str(corrected_text or "").strip(),
                str(label or "").strip(),
                str(evidence_hash or "").strip(),
                now,
                now,
            ),
        )
        self._conn.commit()
        return {
            "id": int(cursor.lastrowid),
            "observation_id": str(observation_id or "").strip(),
            "end_date": str(end_date or "").strip(),
            "purpose_id": str(purpose_id or "").strip(),
            "kind": str(kind or "").strip(),
            "original_text": str(original_text or "").strip(),
            "corrected_text": str(corrected_text or "").strip(),
            "label": str(label or "").strip(),
            "evidence_hash": str(evidence_hash or "").strip(),
            "created_at": now,
        }

    def list_agent_corrections(self, end_date: str, purpose_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT observation_id,end_date,purpose_id,kind,original_text,"
            "corrected_text,label,evidence_hash,created_at "
            "FROM agent_corrections "
            "WHERE end_date=? AND purpose_id=? "
            "ORDER BY created_at ASC",
            (str(end_date or "").strip(), str(purpose_id or "").strip()),
        ).fetchall()
        return [
            {
                "observation_id": row[0],
                "end_date": row[1],
                "purpose_id": row[2],
                "kind": row[3],
                "original_text": row[4],
                "corrected_text": row[5],
                "label": row[6],
                "evidence_hash": row[7],
                "created_at": row[8],
            }
            for row in rows
        ]

    def app_label_map(self) -> dict[str, str]:
        """Return app -> user label mapping (labels survive app-name changes)."""
        rows = self._conn.execute(
            "SELECT app, label FROM app_labels WHERE label<>''"
        ).fetchall()
        return {app: label for app, label in rows}

    def save_app_label(self, app: str, label: str) -> dict:
        """Upsert a user label for an app; an empty label removes it."""
        app = (app or "").strip()
        label = (label or "").strip()[:80]
        now = datetime.now().isoformat(timespec="seconds")
        if not app:
            raise ValueError("缺少应用名")
        if label:
            self._conn.execute(
                "INSERT INTO app_labels(app,label,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(app) DO UPDATE SET "
                "label=excluded.label, updated_at=excluded.updated_at",
                (app, label, now),
            )
        else:
            self._conn.execute("DELETE FROM app_labels WHERE app=?", (app,))
        self._conn.commit()
        return {"app": app, "label": label, "updated_at": now}

    def personal_reference(
        self,
        metric_id: str,
        date: str,
        minimum_coverage_ratio: float = 0.8,
        _metrics_cache: dict[str, dict] | None = None,
    ) -> dict:
        extractors = {
            "IR-EVT-001": lambda metrics: metrics["events"]["keyboard_down_count"],
            "IR-EVT-002": lambda metrics: metrics["events"]["mouse_button_count"],
            "IR-EVT-003": lambda metrics: metrics["events"]["scroll_event_count"],
            "IR-EVT-004": lambda metrics: metrics["events"]["input_event_count"],
            "IR-FG-001": lambda metrics: metrics["foreground_seconds"],
        }
        if metric_id not in extractors:
            raise ValueError("unsupported personal reference metric")
        gate = max(0.0, min(float(minimum_coverage_ratio), 1.0))
        target = datetime.fromisoformat(date or local_now().strftime("%Y-%m-%d"))
        stratum = "weekday" if target.weekday() < 5 else "weekend"
        cache = _metrics_cache if _metrics_cache is not None else {}

        def _get_day_metrics(local_date: str) -> dict:
            cached = cache.get(local_date)
            if cached is None:
                cached = self.day_metrics(local_date)
                cache[local_date] = cached
            return cached

        valid_days = []
        for offset in range(28, 0, -1):
            candidate = target - timedelta(days=offset)
            candidate_stratum = "weekday" if candidate.weekday() < 5 else "weekend"
            if candidate_stratum != stratum:
                continue
            local_date = candidate.strftime("%Y-%m-%d")
            metrics = _get_day_metrics(local_date)
            ratio = metrics["coverage"].get("ratio")
            if ratio is None or ratio < gate:
                continue
            valid_days.append({
                "date": local_date,
                "value": extractors[metric_id](metrics),
                "coverage_ratio": ratio,
            })

        current = _get_day_metrics(target.strftime("%Y-%m-%d"))
        current_ratio = current["coverage"].get("ratio")
        current_value = (
            extractors[metric_id](current)
            if current_ratio is not None and current_ratio >= gate
            else None
        )
        result = personal_reference_summary(
            [row["value"] for row in valid_days],
            current_value=current_value,
        )
        result.update({
            "source_metric_id": metric_id,
            "window_days": 28,
            "stratum": stratum,
            "reference_end_exclusive": target.strftime("%Y-%m-%d"),
            "valid_days": valid_days,
            "current": {
                "date": target.strftime("%Y-%m-%d"),
                "value": current_value,
                "coverage_ratio": current_ratio,
            },
            "coverage_gate": {
                "minimum_ratio": gate,
                "status": "provisional",
                "kind": "visible_product_parameter",
            },
        })
        return result

    def today_stats(self) -> dict:
        today = datetime.now().strftime("%Y-%m-%d")
        return self.day_stats(today)

    def day_stats(self, date: str) -> dict:
        date = date or datetime.now().strftime("%Y-%m-%d")
        now = datetime.now().isoformat(timespec="seconds")
        hourly_keys = self._hourly_table("keystrokes", date)
        hourly_mouse = self._hourly_table("mouse_events", date)
        total_keys = sum(hourly_keys)
        total_mouse = sum(hourly_mouse)
        hourly = [hourly_keys[i] + hourly_mouse[i] for i in range(24)]

        rows = self._app_usage_for_day(date, now, include_title=True)

        apps = []
        total_time = 0.0
        for app, seconds, title, path in rows:
            seconds = seconds if seconds and seconds > 0 else 0
            total_time += seconds
            apps.append({
                "app": app,
                "seconds": round(seconds),
                "title": title or "",
                "path": path or "",
            })

        responses = int(total_keys or 0) + int(total_mouse or 0)
        peak_hour = max(range(24), key=lambda h: hourly[h]) if responses else None
        peak_value = hourly[peak_hour] if peak_hour is not None else 0
        v2 = self.day_metrics(date)
        foreground_source = "v2_foreground_intervals"
        displayed_foreground_seconds = (
            v2["foreground_seconds"]
            if v2.get("foreground_available")
            else round(total_time)
        )
        if not v2.get("foreground_available"):
            foreground_source = "legacy_app_usage_fallback"

        return {
            "date": date,
            "is_today": date == datetime.now().strftime("%Y-%m-%d"),
            "keystrokes": int(total_keys or 0),
            "mouse_events": int(total_mouse or 0),
            "responses": responses,
            "total_seconds": displayed_foreground_seconds,
            "foreground_seconds": displayed_foreground_seconds,
            "foreground_source": foreground_source,
            "mouse_button_events": v2["events"]["mouse_button_count"],
            "scroll_events": v2["events"]["scroll_event_count"],
            "mouse_split_available": v2["events"]["split_available"],
            "input_events": v2["events"]["input_event_count"],
            "coverage": v2["coverage"],
            "metric_version": v2["metric_version"],
            "peak_hour": peak_hour,
            "peak_value": peak_value,
            "apps": apps[:20],
        }

    def _hourly_table(self, table: str, date: str) -> list[int]:
        bounds = self._day_range_bounds(date)
        if bounds is not None:
            rows = self._conn.execute(
                f"SELECT substr(ts,12,2) as h, SUM(count) "
                f"FROM {table} WHERE ts >= ? AND ts < ? "
                "GROUP BY h ORDER BY h",
                bounds,
            ).fetchall()
        else:
            rows = self._conn.execute(
                f"SELECT substr(ts,12,2) as h, SUM(count) "
                f"FROM {table} WHERE substr(ts,1,10)=? "
                "GROUP BY h ORDER BY h",
                (date,),
            ).fetchall()
        data = [0] * 24
        for h, c in rows:
            data[int(h)] = int(c or 0)
        return data

    def hourly_chart(self, date: str) -> list[int]:
        k = self._hourly_table("keystrokes", date)
        m = self._hourly_table("mouse_events", date)
        return [k[i] + m[i] for i in range(24)]

    def app_chart(self, date: str) -> list:
        now = datetime.now().isoformat(timespec="seconds")
        labels = self.app_label_map()
        rows = self._app_usage_for_day(date, now, include_title=False, limit=None)
        bounds = self._day_range_bounds(date)
        if bounds is not None:
            interactions = self._conn.execute(
                "SELECT ai.app, SUM(ai.keyboard), SUM(ai.mouse), "
                "  COALESCE(NULLIF(MAX(ai.path), ''), MAX(ap.path), '') AS path "
                "FROM app_interactions ai LEFT JOIN app_paths ap ON ap.app=ai.app "
                "WHERE ai.ts >= ? AND ai.ts < ? "
                "GROUP BY ai.app",
                bounds,
            ).fetchall()
        else:
            interactions = self._conn.execute(
                "SELECT ai.app, SUM(ai.keyboard), SUM(ai.mouse), "
                "  COALESCE(NULLIF(MAX(ai.path), ''), MAX(ap.path), '') AS path "
                "FROM app_interactions ai LEFT JOIN app_paths ap ON ap.app=ai.app "
                "WHERE substr(ai.ts,1,10)=? "
                "GROUP BY ai.app",
                (date,),
            ).fetchall()
        interaction_map = {}
        for app, keyboard, mouse, path in interactions:
            keyboard = int(keyboard or 0)
            mouse = int(mouse or 0)
            interaction_map[app] = {
                "keyboard": keyboard,
                "mouse": mouse,
                "responses": keyboard + mouse,
                "path": path or "",
            }

        apps = {}
        for app, seconds, path in rows:
            apps[app] = {
                "app": app,
                "seconds": round(max(seconds or 0, 0)),
                "path": path or "",
            }
        for app, interaction in interaction_map.items():
            apps.setdefault(app, {"app": app, "seconds": 0, "path": interaction.get("path", "")})
            if interaction.get("path") and not apps[app].get("path"):
                apps[app]["path"] = interaction["path"]

        total_seconds = sum(row.get("seconds", 0) for row in apps.values())
        total_responses = sum(row.get("responses", 0) for row in interaction_map.values())
        result = []
        for app, row in apps.items():
            interaction = interaction_map.get(app, {})
            keyboard = int(interaction.get("keyboard") or 0)
            mouse = int(interaction.get("mouse") or 0)
            responses = keyboard + mouse
            seconds = int(row.get("seconds") or 0)
            result.append({
                "app": app,
                "label": labels.get(app, ""),
                "seconds": seconds,
                "path": row.get("path") or "",
                "keyboard": keyboard,
                "mouse": mouse,
                "responses": responses,
                "duration_share": round(seconds / total_seconds, 4) if total_seconds else 0,
                "response_share": round(responses / total_responses, 4) if total_responses else 0,
                "response_density": round(responses / max(1, seconds / 60), 2) if seconds else 0,
            })
        result.sort(key=lambda item: (item["responses"], item["seconds"]), reverse=True)
        return result[:10]

    def hour_detail(self, date: str, hour: int) -> dict:
        date = date or datetime.now().strftime("%Y-%m-%d")
        hour = max(0, min(23, int(hour or 0)))
        hour_lo = f"{date}T{hour:02d}:"
        hour_hi = f"{date}T{hour:02d};"
        keys_by_day, mouse_by_day, archived = self._hourly_inputs(date, date)
        keyboard = keys_by_day.get(date, [0] * 24)[hour]
        mouse = mouse_by_day.get(date, [0] * 24)[hour]
        rows = self._conn.execute(
            "SELECT ai.app, SUM(ai.keyboard), SUM(ai.mouse), "
            "  COALESCE(NULLIF(MAX(ai.path), ''), MAX(ap.path), '') AS path "
            "FROM app_interactions ai LEFT JOIN app_paths ap ON ap.app=ai.app "
            "WHERE ai.ts >= ? AND ai.ts < ? "
            "GROUP BY ai.app",
            (hour_lo, hour_hi),
        ).fetchall()
        apps = []
        total = 0
        for app, keys, clicks, path in rows:
            keys = int(keys or 0)
            clicks = int(clicks or 0)
            responses = keys + clicks
            total += responses
            apps.append({
                "app": app,
                "path": path or "",
                "keyboard": keys,
                "mouse": clicks,
                "responses": responses,
            })
        apps.sort(key=lambda item: item["responses"], reverse=True)
        for app in apps:
            app["share"] = round(app["responses"] / total, 4) if total else 0
        hour_start = datetime.fromisoformat(f"{date}T{hour:02d}:00:00")
        hour_end = hour_start + timedelta(hours=1)
        fg_use_end = self._prefer_end_index("foreground_intervals", "started_at", "ended_at", date)
        fg_start_expr = "+started_at" if fg_use_end else "started_at"
        fg_end_expr = "ended_at" if fg_use_end else "+ended_at"
        foreground_seconds = self._conn.execute(
            "SELECT COALESCE(SUM(MAX(0, (MIN(julianday(ended_at),julianday(?,'utc')) "
            "- MAX(julianday(started_at),julianday(?,'utc'))) * 86400)),0) "
            f"FROM foreground_intervals WHERE health_state='running' AND {fg_start_expr} < ? AND {fg_end_expr} >= ?",
            (hour_end.isoformat(), hour_start.isoformat(), (hour_end + timedelta(days=2)).date().isoformat(),
             (hour_start - timedelta(days=2)).date().isoformat()),
        ).fetchone()[0]
        healthy, unknown = self._hourly_observations(hour_start, hour_end)[0]
        coverage = coverage_result(healthy + unknown, healthy, unknown)
        coverage["observed_seconds"] = None if date in archived else healthy
        return {
            "date": date,
            "hour": hour,
            "keyboard": int(keyboard or 0),
            "mouse": int(mouse or 0),
            "responses": int(keyboard or 0) + int(mouse or 0),
            "foreground_seconds": round(foreground_seconds),
            "coverage": coverage,
            "apps": apps[:8],
        }

    def daily_summary(self, date: str) -> dict:
        bounds = self._day_range_bounds(date)
        if bounds is not None:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(count),0) FROM keystrokes WHERE ts >= ? AND ts < ?",
                bounds,
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(count),0) FROM keystrokes WHERE substr(ts,1,10)=?",
                (date,),
            ).fetchone()
        return {"date": date, "keystrokes": row[0]}

    def app_detail(self, app: str, date: str) -> dict:
        bounds = self._day_range_bounds(date)
        if bounds is not None:
            rows = self._conn.execute(
                "SELECT start, end, title FROM app_usage "
                "WHERE app=? AND start >= ? AND start < ? ORDER BY start",
                (app, bounds[0], bounds[1]),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT start, end, title FROM app_usage "
                "WHERE app=? AND substr(start,1,10)=? ORDER BY start",
                (app, date),
            ).fetchall()
        sessions = []
        now_dt = datetime.now()
        for s, e, t in rows:
            start_dt = self._dt(s, now_dt)
            end_dt = self._dt(e, now_dt) if e else now_dt
            dur = max(0.0, (end_dt - start_dt).total_seconds())
            sessions.append({
                "start": s[11:19],
                "end": (e or now_dt.isoformat())[11:19],
                "duration": round(dur),
                "title": t or "",
            })
        total = sum(s["duration"] for s in sessions)
        labels = self.app_label_map()
        return {
            "app": app,
            "label": labels.get(app, ""),
            "date": date,
            "sessions": sessions,
            "total_seconds": total,
        }

    def _dt(self, value: str | None, fallback: datetime) -> datetime:
        if not value:
            return fallback
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is not None:
                return parsed.replace(tzinfo=None)
            return parsed
        except ValueError:
            return fallback

    def _range(self, days: int, end_date: str = "") -> tuple[datetime, datetime, list[str]]:
        days = max(1, min(int(days or 1), 365))
        now = datetime.now()
        if end_date:
            now = min(now, datetime.combine(datetime.strptime(end_date, "%Y-%m-%d").date(), time.max))
        start_day = (now - timedelta(days=days - 1)).date()
        start = datetime.combine(start_day, time.min)
        dates = [(start_day + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days)]
        return start, now, dates

    def app_analysis(self, app: str, days: int = 7, end_date: str = "") -> dict:
        app = (app or "").strip()
        start, end, dates = self._range(days, end_date)
        now_iso = end.isoformat()
        start_iso = start.isoformat(timespec="seconds")
        end_iso = (end + timedelta(microseconds=1)).isoformat()
        path_row = self._conn.execute("SELECT path FROM app_paths WHERE app=?", (app,)).fetchone()
        known_path = path_row[0] if path_row else ""

        rows = self._conn.execute(
            "SELECT start, COALESCE(end, ?), title, path "
            "FROM app_usage "
            "WHERE app=? AND start < ? AND COALESCE(end, ?) > ? "
            "ORDER BY start",
            (now_iso, app, end_iso, now_iso, start_iso),
        ).fetchall()

        daily = {d: 0.0 for d in dates}
        heatmap = {d: [0.0] * 24 for d in dates}
        hourly = [0.0] * 24
        sessions = []
        titles: dict[str, float] = {}
        path = known_path

        for raw_start, raw_end, title, row_path in rows:
            row_start = self._dt(raw_start, start)
            row_end = self._dt(raw_end, end)
            clipped_start = max(row_start, start)
            clipped_end = min(row_end, end)
            if clipped_end <= clipped_start:
                continue
            if row_path:
                path = row_path

            duration = (clipped_end - clipped_start).total_seconds()
            sessions.append({
                "date": clipped_start.strftime("%Y-%m-%d"),
                "start": clipped_start.isoformat(timespec="seconds"),
                "end": clipped_end.isoformat(timespec="seconds"),
                "duration": round(duration),
                "title": title or "",
                "path": row_path or known_path or "",
            })
            if title:
                titles[title] = titles.get(title, 0.0) + duration

            cursor = clipped_start
            while cursor < clipped_end:
                next_hour = cursor.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
                segment_end = min(next_hour, clipped_end)
                seconds = (segment_end - cursor).total_seconds()
                d = cursor.strftime("%Y-%m-%d")
                h = cursor.hour
                if d in daily:
                    daily[d] += seconds
                    heatmap[d][h] += seconds
                    hourly[h] += seconds
                cursor = segment_end

        total_seconds = round(sum(daily.values()))
        session_count = len(sessions)
        longest = max((s["duration"] for s in sessions), default=0)
        peak_hour = max(range(24), key=lambda h: hourly[h]) if total_seconds else None
        top_titles = [
            {"title": title, "seconds": round(seconds)}
            for title, seconds in sorted(titles.items(), key=lambda item: item[1], reverse=True)[:5]
        ]
        interaction_rows = self._conn.execute(
            "SELECT substr(ts,1,10) AS d, CAST(substr(ts,12,2) AS INTEGER) AS h, "
            "  SUM(keyboard), SUM(mouse) "
            "FROM app_interactions "
            "WHERE app=? AND ts>=? AND ts<? "
            "GROUP BY d, h ORDER BY d, h",
            (app, start_iso, end_iso),
        ).fetchall()
        interaction_daily = {d: {"keyboard": 0, "mouse": 0} for d in dates}
        interaction_heatmap = {d: [{"keyboard": 0, "mouse": 0} for _ in range(24)] for d in dates}
        interaction_hourly = [{"keyboard": 0, "mouse": 0} for _ in range(24)]
        keyboard_total = 0
        mouse_total = 0
        for d, h, keys, clicks in interaction_rows:
            if d not in interaction_daily or h is None or h < 0 or h > 23:
                continue
            keys = int(keys or 0)
            clicks = int(clicks or 0)
            keyboard_total += keys
            mouse_total += clicks
            interaction_daily[d]["keyboard"] += keys
            interaction_daily[d]["mouse"] += clicks
            interaction_heatmap[d][h]["keyboard"] += keys
            interaction_heatmap[d][h]["mouse"] += clicks
            interaction_hourly[h]["keyboard"] += keys
            interaction_hourly[h]["mouse"] += clicks
        response_total = keyboard_total + mouse_total

        return {
            "app": app,
            "label": self.app_label_map().get(app, ""),
            "path": path or "",
            "days": len(dates),
            "date_start": dates[0] if dates else "",
            "date_end": dates[-1] if dates else "",
            "total_seconds": total_seconds,
            "today_seconds": round(daily.get(datetime.now().strftime("%Y-%m-%d"), 0)),
            "selected_day_seconds": round(daily[dates[-1]]),
            "session_count": session_count,
            "average_session_seconds": round(total_seconds / session_count) if session_count else 0,
            "longest_session_seconds": longest,
            "active_hours": sum(1 for value in hourly if value > 0),
            "peak_hour": peak_hour,
            "keyboard": keyboard_total,
            "mouse": mouse_total,
            "responses": response_total,
            "response_density": round(response_total / max(1, total_seconds / 60), 2) if total_seconds else 0,
            "interaction_source": "direct" if response_total else "duration_only",
            "first_seen": sessions[0]["start"] if sessions else "",
            "last_seen": sessions[-1]["end"] if sessions else "",
            "daily": [{"date": d, "seconds": round(daily[d])} for d in dates],
            "hourly": [round(v) for v in hourly],
            "heatmap": [{"date": d, "hourly": [round(v) for v in heatmap[d]]} for d in dates],
            "interaction_daily": [
                {
                    "date": d,
                    "keyboard": interaction_daily[d]["keyboard"],
                    "mouse": interaction_daily[d]["mouse"],
                    "responses": interaction_daily[d]["keyboard"] + interaction_daily[d]["mouse"],
                }
                for d in dates
            ],
            "interaction_hourly": [
                {
                    "hour": h,
                    "keyboard": row["keyboard"],
                    "mouse": row["mouse"],
                    "responses": row["keyboard"] + row["mouse"],
                }
                for h, row in enumerate(interaction_hourly)
            ],
            "interaction_heatmap": [
                {
                    "date": d,
                    "hourly": [
                        {
                            "keyboard": cell["keyboard"],
                            "mouse": cell["mouse"],
                            "responses": cell["keyboard"] + cell["mouse"],
                        }
                        for cell in interaction_heatmap[d]
                    ],
                }
                for d in dates
            ],
            "sessions": list(reversed(sessions[-30:])),
            "top_titles": top_titles,
        }

    def export_data(self, days: int = 30) -> dict:
        start, end, dates = self._range(days)
        now_iso = end.isoformat(timespec="seconds")
        start_iso = start.isoformat(timespec="seconds")
        end_iso = end.isoformat(timespec="seconds")
        heatmap = self.heatmap_data(len(dates), False, include_coverage=False)
        daily = []
        for row in heatmap:
            keyboard = sum(row.get("keyboard_hourly", []))
            mouse = sum(row.get("mouse_hourly", []))
            daily.append({
                "date": row["date"],
                "keyboard": keyboard,
                "mouse": mouse,
                "responses": keyboard + mouse,
            })

        use_end = self._prefer_end_index("app_usage", "start", "end", start_iso[:10])
        start_expr = "+start" if use_end else "start"
        end_expr = "end" if use_end else "+end"
        app_rows = self._conn.execute(
            "WITH matched AS ("
            f"  SELECT app, path, start, end FROM app_usage "
            f"  WHERE {start_expr} < ? AND {end_expr} > ? AND LOWER(app) NOT IN {self._LOCK_PROCESSES_SQL} "
            "  UNION ALL "
            f"  SELECT app, path, start, end FROM app_usage "
            f"  WHERE start < ? AND end IS NULL AND ? > ? AND LOWER(app) NOT IN {self._LOCK_PROCESSES_SQL}"
            ") "
            "SELECT au.app, "
            "  SUM(MAX(0.0, (julianday(MIN(substr(COALESCE(au.end, ?), 1, 19), ?)) "
            "     - julianday(MAX(substr(au.start, 1, 19), ?))) * 86400)) AS dur_s, "
            "  COALESCE(NULLIF(MAX(au.path), ''), MAX(ap.path), '') AS path "
            "FROM matched au LEFT JOIN app_paths ap ON ap.app=au.app "
            "GROUP BY au.app HAVING dur_s > 0 ORDER BY dur_s DESC",
            (end_iso, start_iso, end_iso, now_iso, start_iso, now_iso[:19], end_iso[:19], start_iso[:19]),
        ).fetchall()
        applications = [
            {"app": app, "seconds": round(max(seconds or 0, 0)), "path": path or ""}
            for app, seconds, path in app_rows
        ]

        session_rows = self._conn.execute(
            "WITH matched AS ("
            f"  SELECT app, title, path, start, end FROM app_usage "
            f"  WHERE {start_expr} < ? AND {end_expr} > ? AND LOWER(app) NOT IN {self._LOCK_PROCESSES_SQL} "
            "  UNION ALL "
            f"  SELECT app, title, path, start, end FROM app_usage "
            f"  WHERE start < ? AND end IS NULL AND ? > ? AND LOWER(app) NOT IN {self._LOCK_PROCESSES_SQL}"
            ") "
            "SELECT au.app, au.title, COALESCE(NULLIF(au.path, ''), ap.path, ''), au.start, COALESCE(au.end, ?) "
            "FROM matched au LEFT JOIN app_paths ap ON ap.app=au.app "
            "ORDER BY au.start DESC",
            (end_iso, start_iso, end_iso, now_iso, start_iso, now_iso),
        ).fetchall()
        sessions = []
        for app, title, path, raw_start, raw_end in session_rows:
            row_start = self._dt(raw_start, start)
            row_end = self._dt(raw_end, end)
            clipped_start = max(row_start, start)
            clipped_end = min(row_end, end)
            if clipped_end <= clipped_start:
                continue
            sessions.append({
                "app": app,
                "title": title or "",
                "path": path or "",
                "start": clipped_start.isoformat(timespec="seconds"),
                "end": clipped_end.isoformat(timespec="seconds"),
                "seconds": round((clipped_end - clipped_start).total_seconds()),
            })

        interaction_rows = self._conn.execute(
            "SELECT ai.app, COALESCE(NULLIF(ai.path, ''), ap.path, ''), ai.ts, ai.keyboard, ai.mouse "
            "FROM app_interactions ai LEFT JOIN app_paths ap ON ap.app=ai.app "
            "WHERE ai.ts>=? AND ai.ts<=? "
            "ORDER BY ai.ts DESC",
            (start_iso, end_iso),
        ).fetchall()
        interactions = [
            {
                "app": app,
                "path": path or "",
                "ts": ts,
                "keyboard": int(keyboard or 0),
                "mouse": int(mouse or 0),
                "responses": int(keyboard or 0) + int(mouse or 0),
            }
            for app, path, ts, keyboard, mouse in interaction_rows
        ]

        return {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "range": {"start": dates[0], "end": dates[-1], "days": len(dates)},
            "today": self.today_stats(),
            "daily": daily,
            "heatmap": heatmap,
            "applications": applications,
            "sessions": sessions,
            "interactions": interactions,
        }

    def _previous_insight(self) -> dict | None:
        row = self._conn.execute(
            "SELECT generated_at, responses, active_seconds, top_app, peak_hour, summary "
            "FROM insight_history ORDER BY generated_at DESC LIMIT 1"
        ).fetchone()
        if not row:
            return None
        generated_at, responses, active_seconds, top_app, peak_hour, summary = row
        return {
            "generated_at": generated_at,
            "responses": responses,
            "active_seconds": active_seconds,
            "top_app": top_app,
            "peak_hour": peak_hour,
            "summary": summary,
        }

    def _save_insight(self, result: dict):
        summary = "；".join((result.get("findings") or result.get("judgments") or [])[:2])
        top_app = ((result.get("summary") or {}).get("top_app") or {}).get("app", "")
        self._conn.execute(
            "INSERT INTO insight_history(generated_at,responses,active_seconds,top_app,peak_hour,summary) "
            "VALUES(?,?,?,?,?,?)",
            (
                result.get("generated_at", datetime.now().isoformat(timespec="seconds")),
                int((result.get("summary") or {}).get("responses") or 0),
                int((result.get("summary") or {}).get("average_daily_seconds") or 0),
                top_app or "",
                (result.get("summary") or {}).get("peak_hour"),
                summary,
            ),
        )
        self._conn.execute(
            "DELETE FROM insight_history WHERE id NOT IN "
            "(SELECT id FROM insight_history ORDER BY generated_at DESC LIMIT 2)"
        )
        self._conn.commit()

    def _comparison_text(self, previous: dict | None, responses: int, avg_seconds: int, top_app: dict, peak_hour):
        if not previous:
            return "这是第一次生成分析，还没有上次结果可以比较。"
        prev_responses = int(previous.get("responses") or 0)
        prev_seconds = int(previous.get("active_seconds") or 0)
        resp_delta = responses - prev_responses
        sec_delta = avg_seconds - prev_seconds
        parts = []
        if abs(resp_delta) < max(50, prev_responses * 0.05):
            parts.append("手感响应变化不大")
        elif resp_delta > 0:
            parts.append(f"手感响应多了约 {resp_delta} 次")
        else:
            parts.append(f"手感响应少了约 {abs(resp_delta)} 次")
        if abs(sec_delta) < 10 * 60:
            parts.append("日均前台时长基本持平")
        elif sec_delta > 0:
            parts.append(f"日均前台时长增加约 {round(sec_delta / 60)} 分钟")
        else:
            parts.append(f"日均前台时长减少约 {round(abs(sec_delta) / 60)} 分钟")
        prev_app = previous.get("top_app") or ""
        current_app = top_app.get("app") if top_app else ""
        if prev_app and current_app and prev_app != current_app:
            parts.append(f"主场应用从 {self._app_display_name(prev_app)} 变成 {self._app_display_name(current_app)}")
        elif current_app:
            parts.append(f"主场应用仍然是 {self._app_display_name(current_app)}")
        return "跟上次相比，" + "，".join(parts) + "。"

    def _app_display_name(self, app: str) -> str:
        name = (app or "").strip()
        stem = name[:-4] if name.lower().endswith(".exe") else name
        lower = stem.lower()
        if lower in {"interactionrhythm", "typetracker"} or name in {"交互节律", APP_NAME}:
            return APP_NAME
        aliases = {
            "code": "VS Code",
            "codex": "Codex",
            "chrome": "Chrome",
            "msedge": "Edge",
            "explorer": "文件管理器",
            "wechat": "微信",
            "obsidian": "Obsidian",
            "python": "Python",
            "pythonw": "Python",
        }
        return aliases.get(lower, stem or name)

    def _hour_range_text(self, hour: int) -> str:
        return f"{hour:02d}:00-{(hour + 1) % 24:02d}:00"

    def _duration_text(self, seconds: int) -> str:
        seconds = max(0, int(seconds or 0))
        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        if hours and minutes:
            return f"{hours} 小时 {minutes} 分钟"
        if hours:
            return f"{hours} 小时"
        if minutes:
            return f"{minutes} 分钟"
        return f"{seconds} 秒"

    def media_snapshot(self, date: str | None = None) -> dict:
        try:
            date = datetime.fromisoformat(date or "").strftime("%Y-%m-%d")
        except (TypeError, ValueError):
            date = datetime.now().strftime("%Y-%m-%d")

        replay = self.day_replay(date)
        summary = replay.get("summary") or {}
        keyboard = int(summary.get("keyboard") or 0)
        mouse = int(summary.get("mouse") or 0)
        responses = int(summary.get("responses") or keyboard + mouse)
        active_seconds = int(summary.get("active_seconds") or 0)
        peak_hour = summary.get("peak_hour")
        apps = replay.get("app_strength") or []
        top_apps = []
        for app in apps[:5]:
            responses_for_app = int(app.get("responses") or 0)
            seconds_for_app = int(app.get("seconds") or 0)
            top_apps.append({
                "name": self._app_display_name(app.get("app", "")),
                "responses": responses_for_app,
                "seconds": seconds_for_app,
                "density": app.get("response_density") or 0,
            })

        if keyboard > mouse * 1.5:
            rhythm_type = "键盘偏强"
        elif mouse > keyboard * 1.5:
            rhythm_type = "鼠标偏强"
        elif responses:
            rhythm_type = "混合手感"
        else:
            rhythm_type = "安静日"

        lines = [
            f"# {APP_NAME}数字手感快照｜{date}",
            "",
            f"- 手感类型：{rhythm_type}",
            f"- 手感响应：{responses:,} 次（键盘 {keyboard:,} / 鼠标 {mouse:,}）",
            f"- 前台时长：{self._duration_text(active_seconds)}",
        ]
        if peak_hour is not None:
            lines.append(f"- 峰值时段：{self._hour_range_text(int(peak_hour))}")
        else:
            lines.append("- 峰值时段：暂无明确峰值")
        if top_apps:
            app_text = "、".join(
                f"{app['name']} {app['responses']:,} 次" if app["responses"] else app["name"]
                for app in top_apps[:3]
                if app["name"]
            )
            if app_text:
                lines.append(f"- 主场应用：{app_text}")
        lines.extend([
            "",
            "一句话回放：",
            replay.get("conclusion") or "这一天还没有留下清晰手感。",
            "",
            "可讲线索：",
        ])
        for finding in (replay.get("findings") or [])[:3]:
            lines.append(f"- {finding}")
        if not replay.get("findings"):
            lines.append("- 暂时没有足够聚合记录生成稳定线索。")
        lines.extend([
            "",
            f"隐私边界：{APP_NAME}不记录输入内容、具体按键、鼠标坐标、截图或窗口正文；这份快照只来自本机聚合统计。",
        ])

        return {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "scope": "media_snapshot",
            "date": date,
            "summary": {
                "rhythm_type": rhythm_type,
                "keyboard": keyboard,
                "mouse": mouse,
                "responses": responses,
                "active_seconds": active_seconds,
                "foreground_seconds": active_seconds,
                "peak_hour": peak_hour,
                "top_apps": top_apps,
            },
            "headline": f"{date} 的数字手感：{rhythm_type}，{responses:,} 次响应",
            "draft": "\n".join(lines),
            "privacy_note": "只使用本机聚合统计，不包含输入内容、具体按键、鼠标坐标、截图或窗口正文。",
            "source": "local_aggregate",
        }

    def _apps_during_hour(self, sessions: list[dict], date: str, hour: int, limit: int = 2) -> list[str]:
        start = datetime.fromisoformat(f"{date}T{hour:02d}:00:00")
        end = start + timedelta(hours=1)
        app_seconds: dict[str, float] = {}
        for session in sessions:
            try:
                raw_start = datetime.fromisoformat(session["start"])
                raw_end = datetime.fromisoformat(session["end"])
            except (KeyError, ValueError, TypeError):
                continue
            overlap = (min(end, raw_end) - max(start, raw_start)).total_seconds()
            if overlap <= 0:
                continue
            app = self._app_display_name(session.get("app") or "")
            if app:
                app_seconds[app] = app_seconds.get(app, 0) + overlap
        return [
            app for app, _seconds in sorted(app_seconds.items(), key=lambda item: item[1], reverse=True)[:limit]
        ]

    def _recall_lines(self, heatmap: list[dict], sessions: list[dict], limit: int = 3) -> list[str]:
        slots = []
        for day in heatmap:
            date = day.get("date", "")
            keyboard = day.get("keyboard_hourly", [])
            mouse = day.get("mouse_hourly", [])
            for hour in range(24):
                k = int(keyboard[hour]) if hour < len(keyboard) else 0
                m = int(mouse[hour]) if hour < len(mouse) else 0
                total = k + m
                if total > 0:
                    slots.append((total, date, hour, k, m))
        slots.sort(reverse=True)
        lines = []
        for total, date, hour, keyboard, mouse in slots[:limit]:
            apps = self._apps_during_hour(sessions, date, hour)
            app_text = "，主要应用：" + "、".join(apps) if apps else ""
            if keyboard > mouse * 1.5:
                action = "更像连续键盘响应。"
            elif mouse > keyboard * 1.5:
                action = "更像浏览、筛选或整理。"
            else:
                action = "更像边输入边浏览。"
            lines.append(
                f"{date} {self._hour_range_text(hour)} 手感集中{app_text}，{action}"
            )
        return lines

    def _fresh_suggestions(self, base: list[str], limit: int = 3) -> list[str]:
        pool = list(dict.fromkeys(base))
        random.shuffle(pool)
        return pool[:limit]

    def _ranked_suggestions(self, base: list[str], limit: int = 3) -> list[str]:
        result = []
        for text in base:
            if text and text not in result:
                result.append(text)
            if len(result) >= limit:
                break
        return result

    def _interaction_totals(self, start_iso: str, end_iso: str) -> dict[str, dict]:
        rows = self._conn.execute(
            "SELECT ai.app, SUM(ai.keyboard), SUM(ai.mouse), "
            "  COALESCE(NULLIF(MAX(ai.path), ''), MAX(ap.path), '') AS path "
            "FROM app_interactions ai LEFT JOIN app_paths ap ON ap.app=ai.app "
            "WHERE ai.ts>=? AND ai.ts<=? "
            "GROUP BY ai.app",
            (start_iso, end_iso),
        ).fetchall()
        totals = {}
        for app, keyboard, mouse, path in rows:
            keyboard = int(keyboard or 0)
            mouse = int(mouse or 0)
            totals[app] = {
                "app": app,
                "path": path or "",
                "keyboard": keyboard,
                "mouse": mouse,
                "responses": keyboard + mouse,
            }
        return totals

    def _app_strength_findings(
        self,
        apps: list[dict],
        sessions: list[dict],
        interactions: dict[str, dict],
        total_seconds: int,
    ) -> tuple[list[str], list[str], list[dict]]:
        session_counts = Counter(session.get("app") or "" for session in sessions)
        total_responses = sum(row.get("responses", 0) for row in interactions.values())
        rows = []
        known_apps = {app.get("app") for app in apps if app.get("app")}
        ordered_names = [app.get("app") for app in apps if app.get("app")]
        for app in sorted(set(interactions) - known_apps):
            ordered_names.append(app)

        for name in ordered_names:
            display_name = self._app_display_name(name)
            if display_name == APP_NAME or display_name.lower() in {"unknown", "未知", ""}:
                continue
            duration = next((int(app.get("seconds") or 0) for app in apps if app.get("app") == name), 0)
            row = interactions.get(name, {})
            keyboard = int(row.get("keyboard") or 0)
            mouse = int(row.get("mouse") or 0)
            responses = keyboard + mouse
            minutes = max(1, duration / 60) if duration else 1
            duration_share = duration / total_seconds if total_seconds else 0
            response_share = responses / total_responses if total_responses else 0
            density = responses / minutes if duration else 0
            rows.append({
                "app": name,
                "name": display_name,
                "seconds": duration,
                "sessions": int(session_counts.get(name, 0)),
                "keyboard": keyboard,
                "mouse": mouse,
                "responses": responses,
                "duration_share": round(duration_share, 4),
                "response_share": round(response_share, 4),
                "response_density": round(density, 2),
            })

        candidates = []
        advice_candidates = []
        for item in rows:
            name = item["name"]
            seconds = item["seconds"]
            sessions_count = item["sessions"]
            keyboard = item["keyboard"]
            mouse = item["mouse"]
            responses = item["responses"]
            duration_share = item["duration_share"]
            response_share = item["response_share"]
            density = item["response_density"]

            if responses and response_share - duration_share >= 0.12:
                candidates.append((
                    90 + int((response_share - duration_share) * 100),
                    f"{name} 的手感占比高于时长占比，是今天键盘感更强的应用。",
                ))
                advice_candidates.append((
                    90 + int((response_share - duration_share) * 100),
                    "active_task",
                    f"把 {name} 标成今日高强度应用，回看时先问：它是在推进任务、检索资料，还是在做切换中枢。",
                ))
            if seconds >= 20 * 60 and duration_share - response_share >= 0.15:
                candidates.append((
                    82 + int((duration_share - response_share) * 100),
                    f"{name} 停留较长，但键鼠响应不高，更像安静驻留、阅读、观看或等待。",
                ))
                advice_candidates.append((
                    82 + int((duration_share - response_share) * 100),
                    "low_response_stay",
                    f"给 {name} 加一个“安静驻留”标签，它更像阅读、等待或陪伴，不必和高键盘响应应用放在同一种强度里解释。",
                ))
            if sessions_count >= 6 and seconds < 90 * 60 and (responses >= 80 or seconds >= 5 * 60):
                candidates.append((
                    66 + min(12, sessions_count),
                    f"{name} 回返次数偏多，是最近比较明显的碎片回返应用。",
                ))
                advice_candidates.append((
                    66 + min(12, sessions_count),
                    "return_frequency",
                    f"把 {name} 放进“碎片回返”组：它不是主场，但可能解释了今天为什么有很多短切换。",
                ))
            if keyboard >= max(300, mouse * 1.6):
                candidates.append((
                    75 + min(20, keyboard // 300),
                    f"{name} 的键盘响应更突出，更像输入、搜索、整理或开发现场。",
                ))
                advice_candidates.append((
                    75 + min(20, keyboard // 300),
                    "keyboard_break",
                    f"把 {name} 的这段记成“键盘冲刺”，它比单纯时长更能代表今天的数字手感。",
                ))
            if mouse >= max(300, keyboard * 1.6):
                candidates.append((
                    75 + min(20, mouse // 300),
                    f"{name} 的鼠标响应更突出，更像浏览、筛选、调整或文件整理。",
                ))
                advice_candidates.append((
                    75 + min(20, mouse // 300),
                    "mouse_break",
                    f"把 {name} 的这段记成“浏览筛选”，和键盘响应型应用分开看会更有意思。",
                ))
            if responses >= 600 and density >= 80:
                candidates.append((
                    72 + min(20, int(density // 20)),
                    f"{name} 单位时间手感密度偏高，说明这段使用不只是挂着，而是在密集操作。",
                ))
                advice_candidates.append((
                    72 + min(20, int(density // 20)),
                    "high_density",
                    f"把 {name} 记成一次爆发时刻，之后做周报或排位会很有辨识度。",
                ))

        if rows and not candidates:
            lead = max(rows, key=lambda item: (item["responses"], item["seconds"]))
            if lead["responses"]:
                candidates.append((60, f"{lead['name']} 是目前手感最明显的应用，可以继续观察它在不同时间段的变化。"))
            elif lead["seconds"]:
                candidates.append((55, f"{lead['name']} 是目前停留最明显的应用，{APP_NAME} 会继续积累它的键鼠手感。"))

        candidates.sort(key=lambda item: item[0], reverse=True)
        findings = []
        for _score, text in candidates:
            if text not in findings:
                findings.append(text)
            if len(findings) >= 3:
                break

        rows.sort(key=lambda item: (item["responses"], item["seconds"]), reverse=True)
        advice = []
        seen_categories = set()
        for _score, category, text in sorted(advice_candidates, key=lambda item: item[0], reverse=True):
            if category in seen_categories or text in advice:
                continue
            seen_categories.add(category)
            advice.append(text)
            if len(advice) >= 3:
                break
        return findings, advice, rows[:6]

    def day_replay(self, date: str | None = None) -> dict:
        try:
            date = datetime.fromisoformat(date or "").strftime("%Y-%m-%d")
        except (TypeError, ValueError):
            date = datetime.now().strftime("%Y-%m-%d")

        stats = self.day_stats(date)
        apps = self.app_chart(date)
        hourly = self.hourly_chart(date)
        keyboard = int(stats.get("keystrokes") or 0)
        mouse = int(stats.get("mouse_events") or 0)
        responses = keyboard + mouse
        total_seconds = int(stats.get("total_seconds") or 0)
        peak_hour = max(range(24), key=lambda h: hourly[h]) if responses else None
        peak_value = hourly[peak_hour] if peak_hour is not None else 0
        top_app = apps[0] if apps else {"app": "", "seconds": 0, "responses": 0}
        top_app_name = self._app_display_name(top_app.get("app", "")) if top_app.get("app") else ""

        if keyboard > mouse * 1.5:
            rhythm_type = "键盘响应型"
        elif mouse > keyboard * 1.5:
            rhythm_type = "鼠标浏览型"
        else:
            rhythm_type = "混合手感型"

        if responses == 0 and total_seconds == 0:
            conclusion = f"这一天还没有响起来。{APP_NAME} 暂时只能确认记录通道还在等信号。"
        elif responses < 80 or total_seconds < 15 * 60:
            conclusion = "这一天只有一点轻响，更适合先看记录是否连续，不急着判断稳定手感。"
        else:
            app_phrase = f"主场是 {top_app_name}" if top_app_name else "主场应用还不明显"
            hour_phrase = f"高峰在 {peak_hour:02d}:00 左右" if peak_hour is not None else "高峰还不明显"
            conclusion = f"{date} 更像{rhythm_type}手感，{app_phrase}，{hour_phrase}。"

        findings = []
        if peak_hour is not None:
            findings.append(
                f"{self._hour_range_text(peak_hour)} 是这一天最深的小时格，共记录到 {peak_value} 次手感响应。"
            )
        if top_app_name and int(top_app.get("responses") or 0) > 0:
            share = int(round((top_app.get("response_share") or 0) * 100))
            density = top_app.get("response_density") or 0
            findings.append(
                f"{top_app_name} 是这一天最响的应用，约占 {share}% 手感响应，密度约 {density} 次/分。"
            )
        elif top_app_name and int(top_app.get("seconds") or 0) > 0:
            findings.append(
                f"{top_app_name} 停留最明显，更像这一天的安静驻留或主场背景。"
            )
        if responses:
            if keyboard > mouse * 1.5:
                findings.append("键盘响应明显多于鼠标响应，这一天更像输入、搜索、整理或开发现场。")
            elif mouse > keyboard * 1.5:
                findings.append("鼠标响应明显多于键盘响应，这一天更像浏览、筛选、调整或文件整理。")
            else:
                findings.append("键盘和鼠标响应比较接近，这一天更像边输入边浏览的混合节奏。")
        if not findings:
            findings = [
                "还没有足够的键盘、鼠标或应用记录来选出稳定线索。",
                "先看这一天有没有连续记录，比解释原因更重要。",
            ]

        suggestions = []
        if peak_hour is not None:
            suggestions.append(
                f"可以点开 {peak_hour:02d}:00 的小时格，看看那一段的应用构成。"
            )
        if top_app_name and int(top_app.get("responses") or 0) > 0:
            suggestions.append(
                f"可以把 {top_app_name} 这段先记成“主场推进”或“密集操作”，以后做周回放会更容易认出来。"
            )
        elif top_app_name:
            suggestions.append(
                f"可以把 {top_app_name} 暂时看作“安静驻留”，先不把它和高键盘响应应用放在一起解释。"
            )
        if responses == 0:
            suggestions.append("如果这一天本来就很安静，就把它当作空白日留着。")
        elif keyboard > mouse * 1.5:
            suggestions.append("也许值得回看键盘最密的一段：那通常比总时长更能说明这一天的手感。")
        elif mouse > keyboard * 1.5:
            suggestions.append("也许值得回看鼠标最密的一段：它可能对应浏览、筛选或整理。")
        else:
            suggestions.append("也许值得先看前两个应用之间有没有来回切换，而不是只看单个主场。")
        suggestions = self._ranked_suggestions(suggestions + [
            "这一天如果数据偏少，可以先确认记录是否连续，等更完整的一天再解释形状。",
            "回放只适合帮你回忆桌面现场，不需要把它当成效率分数。",
        ])

        return {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "assistant": "手感回放",
            "model": "本地规则分析",
            "model_note": "手感回放当前使用本地规则分析，没有调用外部 AI 模型，记录不会离开本机。",
            "interface": "GET /api/day-replay?date=YYYY-MM-DD",
            "scope": "day",
            "date": date,
            "days": 1,
            "prompt_design": [
                "先回看选中日期，再给线索和下一步。",
                "只使用键盘响应、鼠标响应、小时高峰、应用构成和前台应用时长。",
                "不评价人格，不给效率打分，不假装知道用户真实意图。",
            ],
            "conclusion": conclusion,
            "summary": {
                "keyboard": keyboard,
                "mouse": mouse,
                "responses": responses,
                "active_seconds": total_seconds,
                "foreground_seconds": total_seconds,
                "metric_ids": ["IR-EVT-001", "IR-EVT-004", "IR-FG-001"],
                "peak_hour": peak_hour,
                "top_app": top_app,
            },
            "findings": findings[:3],
            "judgments": findings[:3],
            "suggestions": suggestions[:3],
            "provenance": {
                "metric_version": METRIC_VERSION,
                "metric_ids": ["IR-EVT-001", "IR-EVT-004", "IR-FG-001"],
                "claim_id": "Q01",
                "boundary": "descriptive_personal_recall_only",
            },
            "app_strength": apps[:6],
            "charts": {
                "hourly": hourly,
                "apps": apps[:5],
            },
        }

    def insights(self, days: int = 7) -> dict:
        data = self.export_data(days)
        daily = data["daily"]
        apps = data["applications"]
        heatmap = data["heatmap"]
        sessions = data["sessions"]
        keyboard = sum(row["keyboard"] for row in daily)
        mouse = sum(row["mouse"] for row in daily)
        responses = keyboard + mouse
        total_seconds = sum(app["seconds"] for app in apps)
        avg_responses = round(responses / max(1, len(daily)))
        avg_seconds = round(total_seconds / max(1, len(daily)))
        hourly = [0] * 24
        for day in heatmap:
            for i, value in enumerate(day.get("hourly", [])):
                hourly[i] += value
        peak_hour = max(range(24), key=lambda h: hourly[h]) if responses else None
        peak_day = max(daily, key=lambda row: row["responses"]) if daily else {"date": "", "responses": 0}
        top_app = apps[0] if apps else {"app": "", "seconds": 0}
        top_share = (top_app["seconds"] / total_seconds) if total_seconds else 0
        previous = self._previous_insight()
        recall = self._recall_lines(heatmap, sessions)
        start, end, _dates = self._range(days)
        interactions = self._interaction_totals(start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds"))
        app_findings, app_suggestions, app_strength = self._app_strength_findings(
            apps, sessions, interactions, total_seconds
        )

        if responses == 0 and total_seconds == 0:
            conclusion = f"现在还没有足够的记录。手感回放只能确认 {APP_NAME} 的记录通道已经准备好。"
            findings = [
                "最近还没有记录到键盘、鼠标或应用使用数据。",
                "先正常使用一段时间，再回来查看数字手感线索。",
            ]
            suggestions = self._ranked_suggestions([
                "先正常使用半天，让手感热力图积累出时间块。",
                "如果一直在使用电脑却没有记录，检查后台是否仍在运行。",
                "第一次观察先看记录是否连续，不急着给自己下结论。",
                "等应用强度榜出现稳定名称后，再看具体活动线索。",
                "如果开机自启已打开，明天的数据会更完整。",
            ])
        elif responses < 500 or total_seconds < 20 * 60:
            conclusion = f"当前数据偏少，更适合作为 {APP_NAME} 通道检查，不适合直接判断稳定手感。"
            findings = [
                "当前数据只能看出大概方向，还不能当成稳定的应用画像。",
                "等记录覆盖几个完整时段后，高峰时间和应用主场会更准。",
            ]
            if peak_hour is not None:
                findings.append(f"目前少量记录里，手感响应主要出现在 {peak_hour:02d}:00 左右。")
            for text in app_findings:
                if len(findings) >= 3:
                    break
                if text not in findings:
                    findings.append(text)
            suggestions = self._ranked_suggestions([
                "先积累半天到一天的数据，再看趋势会更稳。",
                "现在可以先确认记录是否连续、应用名称是否正确。",
                "如果某个小时突然变深，可以回忆那一段像不像一次爆发时刻。",
                "数据还少时，先看形状，不急着解释原因。",
                "等有了完整一天，再生成一次更像样的数字手感回放。",
            ])
        else:
            if keyboard > mouse * 1.5:
                rhythm_type = "键盘响应型"
            elif mouse > keyboard * 1.5:
                rhythm_type = "鼠标浏览型"
            else:
                rhythm_type = "混合手感型"
            top_app_name = self._app_display_name(top_app["app"])
            if top_app["app"] and top_share >= 0.5:
                app_phrase = f"主场应用是 {top_app_name}"
            elif top_app["app"] and top_share >= 0.25:
                app_phrase = f"有一个较明显的主场应用：{top_app_name}"
            else:
                app_phrase = "应用分布比较分散"
            hour_phrase = f"高峰多在 {peak_hour:02d}:00 左右" if peak_hour is not None else "高峰时间还不明显"
            conclusion = f"最近 {data['range']['days']} 天呈现{rhythm_type}数字手感，{app_phrase}，{hour_phrase}。"
            context_findings = []
            if avg_seconds >= 8 * 3600:
                context_findings.append("最近每天桌面驻留很长，更像深潜日而不是轻量使用。")
            elif avg_seconds >= 5 * 3600:
                context_findings.append("最近每天桌面活动时间不低，适合看主场应用和爆发时刻。")
            else:
                context_findings.append("最近总时长不算重，重点看有没有集中在某一两个小时里。")

            if peak_hour is not None:
                if peak_hour >= 22 or peak_hour <= 5:
                    context_findings.append(f"高峰在 {peak_hour:02d}:00 左右，今天有一点夜航味道。")
                else:
                    context_findings.append(f"高峰在 {peak_hour:02d}:00 左右，这是今天最明显的键盘时段。")
            findings = []
            for text in app_findings:
                if len(findings) >= 3:
                    break
                if text not in findings:
                    findings.append(text)
            for text in context_findings:
                if len(findings) >= 3:
                    break
                if text not in findings:
                    findings.append(text)

            suggestion_pool = []
            if top_app["app"]:
                suggestion_pool.append(f"可以先看应用强度榜里的 {top_app_name}：它是今天的主场、工具台，还是只是长驻留背景。")
            if peak_hour is not None:
                suggestion_pool.append(f"回看 {peak_hour:02d}:00 左右那一小时：如果热力格连续变深，可以把它标成今天的爆发时刻。")
            if top_share >= 0.45 and top_app["app"]:
                suggestion_pool.append(f"给 {top_app_name} 这段使用起一个名字，例如“主场推进”或“长驻留”，之后做周报会更容易复盘。")
            elif top_share < 0.25:
                suggestion_pool.append("今天应用分布比较散，可以先命名为“碎片风”，重点看哪些应用反复回返。")
            if keyboard > mouse * 1.5:
                suggestion_pool.append("今天更偏键盘响应型，适合从创作、搜索、整理或开发冲刺的角度回看。")
            elif mouse > keyboard * 1.5:
                suggestion_pool.append("今天更偏鼠标浏览型，适合从浏览、筛选、调整或文件整理的角度回看。")
            else:
                suggestion_pool.append("今天是混合手感型，可以先看应用强度榜前两名之间有没有来回切换。")
            suggestion_pool.extend([
                "如果想做分享卡，优先拿“主场应用 + 最深小时 + 一句话标签”这三个元素。",
                "下次打开时可以先看应用强度榜第一名，再回忆它为什么成为今天的主角。",
            ])
            if avg_seconds >= 5 * 3600:
                suggestion_pool.append("如果今天是深潜日，可以在回放里单独保留一个长驻留标签。")
            if peak_hour is not None and (peak_hour >= 22 or peak_hour <= 5):
                suggestion_pool.append("夜间高峰可以先不评价，直接标成“夜航时段”会更准确。")
            if mouse > keyboard * 1.5 and mouse > 1000:
                suggestion_pool.append("鼠标用得多的一天，可以生成“浏览筛选型”应用关系画像。")
            suggestions = self._ranked_suggestions(suggestion_pool + app_suggestions, 3)

        comparison = self._comparison_text(previous, responses, avg_seconds, top_app, peak_hour)
        if previous and comparison and responses >= 500 and total_seconds >= 20 * 60:
            ordered = []
            if findings:
                ordered.append(findings[0])
            ordered.append(comparison)
            ordered.extend(findings[1:])
            findings = list(dict.fromkeys(ordered))[:3]
        result = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "assistant": "手感回放",
            "model": "本地规则分析",
            "model_note": "手感回放当前使用本地规则分析，没有调用外部 AI 模型，记录不会离开本机。",
            "interface": "GET /api/insights?days=7",
            "prompt_design": [
                "先给数字手感画像，再列线索和下一步。",
                "优先具体绑定应用、时间段和可命名标签，少给泛泛提醒。",
                "用键盘响应、鼠标响应、小时高峰、应用主场和前台应用时间段帮助用户回忆也许发生了什么。",
                "不评价人格，不给效率打分，不假装知道用户真实意图。",
                "使用保守表达，保持好玩、克制和可校正。",
            ],
            "days": data["range"]["days"],
            "conclusion": conclusion,
            "summary": {
                "keyboard": keyboard,
                "mouse": mouse,
                "responses": responses,
                "average_daily_responses": avg_responses,
                "average_daily_seconds": avg_seconds,
                "peak_day": peak_day,
                "peak_hour": peak_hour,
                "top_app": top_app,
            },
            "recall": recall,
            "findings": findings[:3],
            "judgments": findings[:3],
            "comparison": comparison,
            "suggestions": suggestions[:3],
            "app_strength": app_strength,
            "charts": {
                "daily": daily,
                "hourly": hourly,
                "apps": apps[:5],
            },
        }
        self._save_insight(result)
        return result

    def date_range(self) -> tuple:
        r1 = self._conn.execute(
            "SELECT MIN(d) FROM ("
            "  SELECT MIN(substr(ts,1,10)) AS d FROM keystrokes "
            "  UNION ALL SELECT MIN(date) FROM daily_totals"
            ")"
        ).fetchone()
        r2 = self._conn.execute(
            "SELECT MAX(d) FROM ("
            "  SELECT MAX(substr(ts,1,10)) AS d FROM keystrokes "
            "  UNION ALL SELECT MAX(date) FROM daily_totals"
            ")"
        ).fetchone()
        return (r1[0], r2[0]) if r1 and r2 else (None, None)

    def _daily_event_totals(self, table: str, start: str, end_inclusive: str | None = None) -> dict[str, int]:
        """Daily sums from raw events, backfilled with daily_totals for compacted dates."""
        detail_column = "keyboard" if table == "keystrokes" else "mouse"
        if end_inclusive is not None:
            end_exclusive = (datetime.strptime(end_inclusive, "%Y-%m-%d").date() + timedelta(days=1)).strftime("%Y-%m-%d")
            raw_rows = self._conn.execute(
                f"SELECT substr(ts,1,10) AS d, SUM(count) FROM {table} "
                "WHERE ts >= ? AND ts < ? GROUP BY d",
                (start, end_exclusive),
            ).fetchall()
            archived_rows = self._conn.execute(
                f"SELECT date, {detail_column} FROM daily_totals "
                "WHERE date >= ? AND date <= ?",
                (start, end_inclusive),
            ).fetchall()
        else:
            raw_rows = self._conn.execute(
                f"SELECT substr(ts,1,10) AS d, SUM(count) FROM {table} "
                "WHERE ts >= ? GROUP BY d",
                (start,),
            ).fetchall()
            archived_rows = self._conn.execute(
                f"SELECT date, {detail_column} FROM daily_totals "
                "WHERE date >= ?",
                (start,),
            ).fetchall()
        totals = {d: int(c or 0) for d, c in raw_rows}
        for d, c in archived_rows:
            if d not in totals:
                totals[d] = int(c or 0)
        return totals

    def daily_keystrokes(self, days: int = 7) -> list:
        cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
        totals = self._daily_event_totals("keystrokes", cutoff)
        return [{"date": d, "count": totals[d]} for d in sorted(totals)]

    def _hourly_inputs(self, first: str, last: str) -> tuple[dict, dict, set[str]]:
        until = (datetime.fromisoformat(last) + timedelta(days=1)).date().isoformat()

        def by_day(table):
            totals = {}
            for day, hour, count in self._conn.execute(
                f"SELECT substr(ts,1,10) AS d, CAST(substr(ts,12,2) AS INTEGER) AS h, SUM(count) "
                f"FROM {table} WHERE ts >= ? AND ts < ? GROUP BY d,h", (first, until)
            ):
                totals.setdefault(day, [0] * 24)[hour] = int(count or 0)
            return totals

        keys, mouse = by_day("keystrokes"), by_day("mouse_events")
        # Retention keeps daily totals longer than raw inputs. Even a partly
        # compacted day cannot establish which remaining zero hours were quiet.
        archived = {
            day for day, k, m in self._conn.execute(
                "SELECT date, keyboard, mouse FROM daily_totals WHERE date >= ? AND date <= ?",
                (first, last),
            ) if k > sum(keys.get(day, ())) or m > sum(mouse.get(day, ()))
        }
        return keys, mouse, archived

    def _hourly_observations(self, start: datetime, end: datetime) -> list[tuple[int, int]]:
        """Healthy and unknown seconds per local clock hour, from one range query."""
        hours = (end - start) // timedelta(hours=1)
        # Convert each civil boundary with the host's date-specific UTC offset.
        # SQLite also supports local dates before the Windows CRT timestamp range.
        bounds = [
            int(row[0]) for row in self._conn.execute(
                "WITH RECURSIVE hours(t) AS (SELECT ? UNION ALL "
                "SELECT datetime(t,'+1 hour') FROM hours WHERE t < ?) "
                "SELECT strftime('%s',t,'utc') FROM hours",
                (start.isoformat(" "), end.isoformat(" ")),
            )
        ]
        changes = {boundary: [0, 0] for boundary in bounds}
        # Timestamps can carry another UTC offset. Pad the indexed text filter,
        # then clip each segment by its actual instant rather than its spelling.
        rows = self._conn.execute(
            "SELECT started_at, ended_at, state FROM observation_segments "
            "WHERE component='collector' AND state IN ('running','degraded','unknown') "
            "AND started_at < ? AND ended_at >= ?",
            ((end + timedelta(days=2)).date().isoformat(), (start - timedelta(days=2)).date().isoformat()),
        )
        for started, ended, state in rows:
            try:
                lo = max(bounds[0], datetime.fromisoformat(started).timestamp())
                hi = min(bounds[-1], datetime.fromisoformat(ended).timestamp())
            except ValueError:
                # Legacy imports may contain unparseable text; it proves no coverage.
                continue
            if lo < hi:
                kind = 0 if state == "running" else 1
                changes.setdefault(lo, [0, 0])[kind] += 1
                changes.setdefault(hi, [0, 0])[kind] -= 1

        # Union overlapping intervals. Conflicting health records describe
        # uncertainty, and must not turn an incomplete hour into a quiet one.
        seconds = [[0, 0] for _ in range(hours)]
        running = uncertain = 0
        previous = bounds[0]
        for instant, (running_delta, uncertain_delta) in sorted(changes.items()):
            if instant > previous and (running or uncertain):
                slot = bisect_right(bounds, previous) - 1
                seconds[slot][1 if uncertain else 0] += instant - previous
            running += running_delta
            uncertain += uncertain_delta
            previous = instant
        return [(round(healthy), round(unknown)) for healthy, unknown in seconds]

    def heatmap_data(
        self, days: int = 7, tomorrow: bool = False, end_date: str | None = None, *, include_coverage: bool = True
    ) -> list:
        """coverage_hourly is healthy collector seconds, or null when hourly inputs were compacted."""
        actual_days = max(1, days)
        today_dt = datetime.now()
        try:
            end_dt = datetime.fromisoformat(end_date) if end_date else today_dt
        except (TypeError, ValueError):
            end_dt = today_dt
        if not end_date and tomorrow:
            end_dt = today_dt + timedelta(days=1)
        if end_dt.date() > today_dt.date():
            end_dt = today_dt
        cutoff = (end_dt - timedelta(days=actual_days - 1)).strftime("%Y-%m-%d")
        end = end_dt.strftime("%Y-%m-%d")

        keyboard_by_day, mouse_by_day, archived = self._hourly_inputs(cutoff, end)
        if include_coverage:
            observed = self._hourly_observations(
                datetime.fromisoformat(cutoff), datetime.fromisoformat(end) + timedelta(days=1)
            )
        today = datetime.now().strftime("%Y-%m-%d")
        result = []
        for i in range(actual_days):
            d = (end_dt - timedelta(days=actual_days - 1 - i)).strftime("%Y-%m-%d")
            keyboard_hourly = keyboard_by_day.get(d, [0] * 24)
            mouse_hourly = mouse_by_day.get(d, [0] * 24)
            hourly = [keyboard_hourly[h] + mouse_hourly[h] for h in range(24)]
            result.append({
                "date": d,
                "hourly": hourly,
                "keyboard_hourly": keyboard_hourly,
                "mouse_hourly": mouse_hourly,
                "isToday": d == today,
            })
            if include_coverage:
                hours = observed[i * 24:(i + 1) * 24]
                result[-1]["coverage_hourly"] = [None] * 24 if d in archived else [healthy for healthy, _ in hours]
        return result

    def _build_month_days(self, base: datetime, next_month: datetime, keyboard: dict[str, int], mouse: dict[str, int]) -> dict:
        days = []
        cursor = base
        while cursor < next_month:
            d = cursor.strftime("%Y-%m-%d")
            keys = keyboard.get(d, 0)
            clicks = mouse.get(d, 0)
            days.append({
                "date": d,
                "keyboard": keys,
                "mouse": clicks,
                "responses": keys + clicks,
            })
            cursor += timedelta(days=1)
        return {"month": base.strftime("%Y-%m"), "days": days}

    def month_heatmap(self, month: str | None = None) -> dict:
        current = datetime.now()
        try:
            base = datetime.strptime((month or current.strftime("%Y-%m")) + "-01", "%Y-%m-%d")
        except (TypeError, ValueError):
            base = current.replace(day=1)
        next_month = (base.replace(day=28) + timedelta(days=4)).replace(day=1)
        start = base.strftime("%Y-%m-%d")
        end = (next_month - timedelta(days=1)).strftime("%Y-%m-%d")

        keyboard = self._daily_event_totals("keystrokes", start, end)
        mouse = self._daily_event_totals("mouse_events", start, end)
        return self._build_month_days(base, next_month, keyboard, mouse)

    def year_heatmap(self, year: str | None = None) -> dict:
        current = datetime.now()
        try:
            year_value = int(year or current.strftime("%Y"))
            if year_value < 2000 or year_value > current.year:
                year_value = current.year
        except (TypeError, ValueError):
            year_value = current.year

        start = f"{year_value}-01-01"
        end = f"{year_value}-12-31"
        keyboard = self._daily_event_totals("keystrokes", start, end)
        mouse = self._daily_event_totals("mouse_events", start, end)
        months = []
        for month in range(1, 13):
            base = datetime(year_value, month, 1)
            next_month = datetime(year_value + 1, 1, 1) if month == 12 else datetime(year_value, month + 1, 1)
            months.append(self._build_month_days(base, next_month, keyboard, mouse))
        return {"year": str(year_value), "months": months}

    def week_summary(self, end_date: str | None = None, days: int = 7) -> dict:
        """Aggregate one bounded review window for the weekly Agent card.

        Model-independent and bounded by the same window used by
        build_weekly_evidence_pack. Peak hours and top apps are derived from
        per-interaction detail, so they are omitted once that detail retention
        has expired; the daily totals keep the card readable regardless.
        """
        day_count = max(1, min(int(days), 31))
        try:
            end_dt = datetime.fromisoformat(str(end_date or "")).replace(tzinfo=local_now().tzinfo)
        except (TypeError, ValueError):
            end_dt = local_now().replace(hour=0, minute=0, second=0, microsecond=0)
        start_dt = end_dt - timedelta(days=day_count - 1)
        start_iso = start_dt.isoformat(timespec="seconds")
        end_iso = (end_dt + timedelta(days=1)).isoformat(timespec="seconds")

        event_row = self._conn.execute(
            "SELECT "
            "COALESCE(SUM(keyboard_down_count),0), "
            "COALESCE(SUM(mouse_button_count),0), "
            "COALESCE(SUM(scroll_event_count),0), "
            "COALESCE(SUM(keyboard_down_count),0)+COALESCE(SUM(mouse_button_count),0)+"
            "COALESCE(SUM(scroll_event_count),0) "
            "FROM interaction_buckets WHERE started_at>=? AND started_at<?",
            (start_iso, end_iso),
        ).fetchone()
        keyboard, buttons, scroll, total = (int(value or 0) for value in event_row)

        peak_rows = self._conn.execute(
            "SELECT CAST(substr(started_at,12,2) AS INTEGER) AS h, "
            "COALESCE(SUM(keyboard_down_count),0)+COALESCE(SUM(mouse_button_count),0)+"
            "COALESCE(SUM(scroll_event_count),0) AS c "
            "FROM interaction_buckets WHERE started_at>=? AND started_at<? "
            "GROUP BY h ORDER BY c DESC LIMIT 3",
            (start_iso, end_iso),
        ).fetchall()
        peak_hours = [
            {"hour": int(h), "count": int(c)}
            for h, c in peak_rows
            if h is not None and int(c or 0) > 0
        ]

        fg_use_end = self._prefer_end_index("foreground_intervals", "started_at", "ended_at", start_dt.strftime("%Y-%m-%d"))
        fg_start_expr = "+started_at" if fg_use_end else "started_at"
        fg_end_expr = "ended_at" if fg_use_end else "+ended_at"
        foreground_row = self._conn.execute(
            "SELECT COALESCE(SUM(MAX(0, "
            "(MIN(julianday(ended_at), julianday(?)) "
            "- MAX(julianday(started_at), julianday(?))) * 86400"
            ")), 0) FROM foreground_intervals "
            f"WHERE health_state='running' AND LOWER(process_name) NOT IN {self._LOCK_PROCESSES_SQL} "
            f"AND {fg_start_expr}<? AND {fg_end_expr}>?",
            (end_iso, start_iso, end_iso, start_iso),
        ).fetchone()
        foreground_seconds = float(foreground_row[0] or 0)

        au_use_end = self._prefer_end_index("app_usage", "start", "end", start_dt.strftime("%Y-%m-%d"))
        au_start_expr = "+start" if au_use_end else "start"
        au_end_expr = "end" if au_use_end else "+end"
        app_rows = self._conn.execute(
            "WITH matched AS ("
            f"  SELECT app, start, end FROM app_usage "
            f"  WHERE {au_start_expr}<? AND {au_end_expr}>? AND LOWER(app) NOT IN {self._LOCK_PROCESSES_SQL} "
            "  UNION ALL "
            f"  SELECT app, start, end FROM app_usage "
            f"  WHERE start<? AND end IS NULL AND ?>? AND LOWER(app) NOT IN {self._LOCK_PROCESSES_SQL}"
            ") "
            "SELECT au.app, COALESCE(SUM(MAX(0.0, "
            "(julianday(MIN(substr(COALESCE(au.end, ?), 1, 19), ?)) "
            "- julianday(MAX(substr(au.start, 1, 19), ?))) * 86400"
            ")), 0) AS secs FROM matched au "
            "GROUP BY au.app HAVING secs > 0 ORDER BY secs DESC LIMIT 5",
            (end_iso, start_iso, end_iso, end_iso, start_iso, end_iso[:19], end_iso[:19], start_iso[:19]),
        ).fetchall()
        top_apps = [
            {"name": app, "seconds": int(round(secs))}
            for app, secs in app_rows
            if secs is not None and float(secs) > 0
        ]
        return {
            "start": start_dt.strftime("%Y-%m-%d"),
            "end": end_dt.strftime("%Y-%m-%d"),
            "days": day_count,
            "keyboard_events": keyboard,
            "mouse_events": buttons,
            "scroll_events": scroll,
            "input_events": total,
            "foreground_seconds": int(round(foreground_seconds)),
            "peak_hours": peak_hours,
            "top_apps": top_apps,
        }

    def week_session_stats(self, end_date: str | None = None, days: int = 7) -> dict:
        """Count foreground sessions fully inside the window and their median dwell.

        Only intervals that start and end inside the review window are counted,
        so durations are not distorted by clipping at the window edges. The
        median is reported instead of the mean because dwell times are heavily
        right-skewed (many short foreground slices), per the robust-statistics
        guidance in the derived-indicator research.
        """
        day_count = max(1, min(int(days), 31))
        try:
            end_dt = datetime.fromisoformat(str(end_date or "")).replace(tzinfo=local_now().tzinfo)
        except (TypeError, ValueError):
            end_dt = local_now().replace(hour=0, minute=0, second=0, microsecond=0)
        start_dt = end_dt - timedelta(days=day_count - 1)
        start_iso = start_dt.isoformat(timespec="seconds")
        end_iso = (end_dt + timedelta(days=1)).isoformat(timespec="seconds")
        rows = self._conn.execute(
            "SELECT started_at, ended_at FROM foreground_intervals "
            f"WHERE health_state='running' AND LOWER(process_name) NOT IN {self._LOCK_PROCESSES_SQL} "
            "AND started_at >= ? AND ended_at <= ?",
            (start_iso, end_iso),
        ).fetchall()
        durs = []
        for started, ended in rows:
            try:
                t0 = datetime.fromisoformat(started)
                t1 = datetime.fromisoformat(ended)
            except (TypeError, ValueError):
                continue
            seconds = (t1 - t0).total_seconds()
            if seconds > 0:
                durs.append(seconds)
        if not durs:
            return {"session_count": 0, "median_dwell_seconds": None}
        durs.sort()
        middle = len(durs) // 2
        if len(durs) % 2:
            median = durs[middle]
        else:
            median = (durs[middle - 1] + durs[middle]) / 2
        return {
            "session_count": len(durs),
            "median_dwell_seconds": int(round(median)),
        }

    def corpus_profile(self) -> dict:
        """Corpus-size profile used by the weekly report's evidence-tier logic.

        Sources mirror ``trend_summary``: ``interaction_buckets`` are canonical
        while retained, and ``daily_totals`` backfill dates whose raw buckets
        have rolled off the 180-day retention window. The profile answers "how
        much history / how many events" without promising per-day detail beyond
        the retention windows.
        """
        first_row = self._conn.execute(
            "SELECT MIN(d) FROM ("
            "  SELECT substr(MIN(started_at),1,10) AS d FROM interaction_buckets "
            "  UNION ALL SELECT MIN(date) AS d FROM daily_totals "
            "  UNION ALL SELECT substr(MIN(started_at),1,10) AS d FROM foreground_intervals"
            ") WHERE d IS NOT NULL AND d<>''"
        ).fetchone()
        last_row = self._conn.execute(
            "SELECT MAX(d) FROM ("
            "  SELECT substr(MAX(started_at),1,10) AS d FROM interaction_buckets "
            "  UNION ALL SELECT MAX(date) AS d FROM daily_totals "
            "  UNION ALL SELECT substr(MAX(started_at),1,10) AS d FROM foreground_intervals"
            ") WHERE d IS NOT NULL AND d<>''"
        ).fetchone()
        first_date = first_row[0] if first_row else None
        last_date = last_row[0] if last_row else None
        history_days = 0
        if first_date and last_date:
            try:
                first_day = datetime.fromisoformat(str(first_date)).date()
                last_day = datetime.fromisoformat(str(last_date)).date()
                history_days = (last_day - first_day).days + 1
            except (TypeError, ValueError):
                history_days = 0
        # 范围谓词走 idx_bucket_started，避免 substr(b.started_at,1,10)=d.date 触发 159 次全表扫描。
        bucket_sum_row = self._conn.execute(
            "SELECT COALESCE(SUM(COALESCE(keyboard_down_count,0) "
            "+ COALESCE(mouse_button_count,0) + COALESCE(scroll_event_count,0)), 0) "
            "FROM interaction_buckets"
        ).fetchone()
        archived_sum_row = self._conn.execute(
            "SELECT COALESCE(SUM(COALESCE(d.keyboard,0) + COALESCE(d.mouse,0)), 0) "
            "FROM daily_totals d "
            "WHERE NOT EXISTS ("
            "  SELECT 1 FROM interaction_buckets b "
            "  WHERE b.started_at >= d.date AND b.started_at < date(d.date, '+1 day')"
            ")"
        ).fetchone()
        total_input = (
            int((bucket_sum_row[0] if bucket_sum_row else 0) or 0)
            + int((archived_sum_row[0] if archived_sum_row else 0) or 0)
        )
        try:
            db_size = self._path.stat().st_size
        except OSError:
            db_size = 0
        return {
            "first_date": first_date,
            "last_date": last_date,
            "history_days": int(history_days),
            "total_input_events": total_input,
            "db_size_mb": round(db_size / 1024 / 1024, 1),
        }

    def trend_summary(self, weeks: int = 12) -> dict:
        """Monday-aligned totals, qualified daily averages and four prior full weeks.

        Retained daily totals remain available as counts even when their
        coverage and event breakdown can no longer be verified. The original
        stratified daily reference is returned separately for existing callers.
        """
        weeks = max(4, min(int(weeks), 26))
        today = local_now().date()
        monday = today - timedelta(days=today.weekday())
        # The last finished week needs four preceding Monday–Sunday peers.
        history_weeks = max(weeks, 6)
        first_monday = monday - timedelta(weeks=history_weeks - 1)
        start_iso = datetime.combine(first_monday, time.min).isoformat(timespec="seconds")
        end_exclusive = datetime.combine(today + timedelta(days=1), time.min)
        end_iso = end_exclusive.isoformat(timespec="seconds")
        end_date_exclusive = end_exclusive.strftime("%Y-%m-%d")

        bucket_rows = self._conn.execute(
            "SELECT substr(started_at,1,10) AS d, "
            "COALESCE(SUM(keyboard_down_count),0), "
            "COALESCE(SUM(mouse_button_count),0), "
            "COALESCE(SUM(scroll_event_count),0) "
            "FROM interaction_buckets "
            "WHERE started_at>=? AND started_at<? "
            "GROUP BY d",
            (start_iso, end_iso),
        ).fetchall()
        daily: dict[str, list] = {
            d: [int(k or 0), int(m or 0), int(s or 0)]
            for d, k, m, s in bucket_rows
        }
        fallback_rows = self._conn.execute(
            "SELECT date, keyboard, mouse FROM daily_totals "
            "WHERE date>=? AND date<?",
            (first_monday.strftime("%Y-%m-%d"), end_date_exclusive),
        ).fetchall()
        for d, k, m in fallback_rows:
            daily.setdefault(d, [int(k or 0), int(m or 0), None])

        # Use the same collector coverage gate as personal_reference. An empty
        # bucket set can mean zero observed events, or no observation at all.
        coverage_days = self._conn.execute("""
            WITH RECURSIVE days(day) AS (
                SELECT date(?) UNION ALL
                SELECT date(day, '+1 day') FROM days WHERE day < date(?)
            ), clipped AS (
                SELECT day, s.state,
                       min(julianday(s.ended_at), julianday(day, '+1 day', 'utc'))
                       - max(julianday(s.started_at), julianday(day, 'utc')) AS duration
                FROM days JOIN observation_segments s
                  ON s.started_at < date(day, '+1 day') AND s.ended_at >= day
                WHERE s.component='collector' AND s.state IN ('running','unknown','degraded')
            )
            SELECT day, sum(CASE WHEN state='running' THEN duration ELSE 0 END), sum(duration)
            FROM clipped WHERE duration > 0 GROUP BY day
        """, (first_monday.isoformat(), today.isoformat())).fetchall()
        coverage = {
            day: coverage_result(expected * 86400, healthy * 86400, 0)["ratio"] or 0
            for day, healthy, expected in coverage_days
        }
        local_tz = local_now().tzinfo
        week_bounds = []
        for offset in range(history_weeks):
            week_start = first_monday + timedelta(days=7 * offset)
            week_end = week_start + timedelta(days=7)
            elapsed_days = min(7, (today - week_start).days + 1)
            ws_dt = datetime.combine(week_start, time.min, tzinfo=local_tz)
            we_dt = datetime.combine(week_start + timedelta(days=elapsed_days), time.min, tzinfo=local_tz)
            week_bounds.append((week_start, week_end, elapsed_days, ws_dt.timestamp(), we_dt.timestamp()))

        # 单次范围索引查询替代循环内 12 次 julianday() 全扫描。
        pad_start = (first_monday - timedelta(days=2)).isoformat()
        pad_end = (today + timedelta(days=3)).isoformat()
        fg_use_end = self._prefer_end_index("foreground_intervals", "started_at", "ended_at", first_monday.isoformat())
        fg_start_expr = "+started_at" if fg_use_end else "started_at"
        fg_end_expr = "ended_at" if fg_use_end else "+ended_at"
        fg_rows = self._conn.execute(
            "SELECT started_at, ended_at FROM foreground_intervals "
            f"WHERE health_state='running' AND LOWER(process_name) NOT IN {self._LOCK_PROCESSES_SQL} "
            f"AND {fg_start_expr} < ? AND {fg_end_expr} > ?",
            (pad_end, pad_start),
        ).fetchall()
        fg_by_week = [0.0] * history_weeks
        window_lo = week_bounds[0][3]
        window_hi = week_bounds[-1][4]
        for raw_start, raw_end in fg_rows:
            try:
                s_dt = datetime.fromisoformat(raw_start)
                e_dt = datetime.fromisoformat(raw_end)
            except (TypeError, ValueError):
                continue
            if s_dt.tzinfo is None:
                s_dt = s_dt.replace(tzinfo=local_tz)
            if e_dt.tzinfo is None:
                e_dt = e_dt.replace(tzinfo=local_tz)
            lo_ts = max(s_dt.timestamp(), window_lo)
            hi_ts = min(e_dt.timestamp(), window_hi)
            if hi_ts <= lo_ts:
                continue
            for idx, (_ws_d, _we_d, _el, ws_ts, we_ts) in enumerate(week_bounds):
                if hi_ts <= ws_ts:
                    break
                if lo_ts >= we_ts:
                    continue
                overlap = min(hi_ts, we_ts) - max(lo_ts, ws_ts)
                if overlap > 0:
                    fg_by_week[idx] += overlap

        weeks_out = []
        for offset, (week_start, week_end, elapsed_days, _ws_ts, _we_ts) in enumerate(week_bounds):
            keys = mouse = scroll = active_days = observed_days = qualified_days = 0
            for i in range(elapsed_days):
                d = (week_start + timedelta(days=i)).strftime("%Y-%m-%d")
                row = daily.get(d)
                ratio = coverage.get(d, 0)
                if row or ratio > 0:
                    observed_days += 1
                if ratio >= 0.8 and (row is None or row[2] is not None):
                    qualified_days += 1
                if not row:
                    continue
                if row[0] or row[1] or row[2]:
                    active_days += 1
                keys += int(row[0] or 0)
                mouse += int(row[1] or 0)
                scroll += int(row[2] or 0)
            input_events = keys + mouse + scroll
            weeks_out.append({
                "week_start": week_start.strftime("%Y-%m-%d"),
                "week_end": (week_end - timedelta(days=1)).strftime("%Y-%m-%d"),
                "through_date": (week_start + timedelta(days=elapsed_days - 1)).isoformat(),
                "input_events": input_events,
                "foreground_seconds": int(round(fg_by_week[offset])),
                "active_days": active_days,
                "is_current": week_start == monday,
                "elapsed_days": elapsed_days,
                "observed_days": observed_days,
                "qualified_days": qualified_days,
                # Existing exports use captured totals per calendar day. Keep
                # incomplete historical totals available, separately from the
                # average that can support a comparison in the trend chart.
                "avg_daily_input": round(input_events / elapsed_days, 1) if observed_days else None,
                "qualified_daily_input": input_events / elapsed_days if qualified_days == elapsed_days else None,
            })

        peers = [row["qualified_daily_input"] for row in weeks_out[-6:-2]]
        week_reference = None
        if all(value is not None for value in peers):
            q1, _, q3 = statistics.quantiles(peers, n=4, method="inclusive")
            week_reference = {"p25": q1, "p75": q3, "week_start": weeks_out[-2]["week_start"]}
        baseline = {}
        shared_metrics_cache: dict[str, dict] = {}
        for metric_id, key in (
            ("IR-EVT-004", "input"),
            ("IR-FG-001", "foreground_seconds"),
        ):
            try:
                ref = self.personal_reference(
                    metric_id, today.isoformat(), _metrics_cache=shared_metrics_cache
                )
            except ValueError:
                ref = {}
            baseline[key] = {
                "median": ref.get("median"),
                "p25": ref.get("p25"),
                "p75": ref.get("p75"),
                "stage": ref.get("stage", "facts_only"),
                "n_valid_days": ref.get("n_valid_days", 0),
            }
        return {
            "weeks": weeks_out[-weeks:],
            "baseline": baseline,
            "week_reference": week_reference,
            "generated_at": datetime.now().isoformat(timespec="seconds"),
        }

    def return_interval_summary(self, days: int = 7) -> dict:
        """Descriptive return-interval and app-switch statistics.

        A return pair is two foreground intervals of the same process with a
        real gap between them. Pairs are skipped when an unknown/lock/sleep
        segment overlaps the gap (the return is not observable, per
        IR-SES-003). Switch count counts adjacent foreground changes where
        the process differs.
        """
        days = max(1, min(int(days or 7), 90))
        start, end, _ = self._range(days)
        start_iso = start.isoformat(timespec="seconds")
        end_iso = end.isoformat(timespec="seconds")

        rows = self._conn.execute(
            "SELECT process_name, started_at, ended_at FROM foreground_intervals "
            f"WHERE health_state='running' AND LOWER(process_name) NOT IN {self._LOCK_PROCESSES_SQL} "
            "AND started_at>=? AND started_at<? "
            "ORDER BY process_name, started_at",
            (start_iso, end_iso),
        ).fetchall()
        gap_rows = self._conn.execute(
            "SELECT started_at, ended_at FROM observation_segments "
            "WHERE component='collector' AND state IN "
            "('unknown','sleeping','locked','paused') "
            "AND started_at<? AND ended_at>?",
            (end_iso, start_iso),
        ).fetchall()
        gap_ranges = []
        for s, e in gap_rows:
            try:
                gap_start = datetime.fromisoformat(s)
                gap_end = datetime.fromisoformat(e)
            except (TypeError, ValueError):
                continue
            if gap_end > gap_start:
                gap_ranges.append((gap_start, gap_end))

        def _overlaps_gap(lo: datetime, hi: datetime) -> bool:
            return any(g_start < hi and g_end > lo for g_start, g_end in gap_ranges)

        by_app: dict[str, list[tuple[datetime, datetime]]] = {}
        intervals: list[tuple[datetime, str]] = []
        for process, started, ended in rows:
            try:
                start_dt = datetime.fromisoformat(started)
                end_dt = datetime.fromisoformat(ended)
            except (TypeError, ValueError):
                continue
            if end_dt <= start_dt:
                continue
            by_app.setdefault(process, []).append((start_dt, end_dt))
            intervals.append((start_dt, process))

        app_stats = []
        for process, seq in by_app.items():
            returns = []
            for prev, cur in zip(seq, seq[1:]):
                gap_start, gap_end = prev[1], cur[0]
                if gap_end <= gap_start:
                    continue
                if _overlaps_gap(gap_start, gap_end):
                    continue
                interval = (gap_end - gap_start).total_seconds()
                if 0 < interval <= 86400 * 2:
                    returns.append(interval)
            if not returns:
                continue
            app_stats.append({
                "name": process,
                "returns": len(returns),
                "median_seconds": round(float(statistics.median(returns))),
            })
        app_stats.sort(key=lambda item: item["returns"], reverse=True)

        intervals.sort(key=lambda item: item[0])
        switch_count = sum(
            1 for prev, cur in zip(intervals, intervals[1:])
            if cur[1] != prev[1]
        )
        active_days = len({item[0].strftime("%Y-%m-%d") for item in intervals})
        return {
            "days": days,
            "active_days": active_days,
            "switch_count": switch_count,
            "switches_per_day": round(switch_count / max(1, active_days), 1),
            "apps": app_stats[:5],
        }

    def build_daily_totals(self) -> int:
        """Materialize day-level keyboard/mouse totals from raw detail rows.

        Idempotent UPSERT that never overwrites an archived day downward if
        raw detail rows were partially compacted or expired.
        """
        rows = self._conn.execute(
            "SELECT d, COALESCE(SUM(keyboard),0), COALESCE(SUM(mouse),0) "
            "FROM ("
            "  SELECT substr(ts,1,10) AS d, SUM(count) AS keyboard, 0 AS mouse "
            "  FROM keystrokes GROUP BY d "
            "  UNION ALL "
            "  SELECT substr(ts,1,10) AS d, 0 AS keyboard, SUM(count) AS mouse "
            "  FROM mouse_events GROUP BY d "
            ") GROUP BY d"
        ).fetchall()
        now = datetime.now().isoformat(timespec="seconds")
        for date, keyboard, mouse in rows:
            keyboard = int(keyboard or 0)
            mouse = int(mouse or 0)
            self._conn.execute(
                "INSERT INTO daily_totals(date,keyboard,mouse,responses,updated_at) "
                "VALUES(?,?,?,?,?) "
                "ON CONFLICT(date) DO UPDATE SET "
                "keyboard=MAX(daily_totals.keyboard, excluded.keyboard), "
                "mouse=MAX(daily_totals.mouse, excluded.mouse), "
                "responses=MAX(daily_totals.keyboard, excluded.keyboard)"
                "+MAX(daily_totals.mouse, excluded.mouse), "
                "updated_at=excluded.updated_at "
                "WHERE excluded.keyboard > daily_totals.keyboard "
                "   OR excluded.mouse > daily_totals.mouse",
                (date, keyboard, mouse, keyboard + mouse, now),
            )
        self._conn.commit()
        return len(rows)

    @staticmethod
    def _midnight_cutoff(days: int) -> str:
        """按本地自然日 00:00:00 对齐保留截止点，防止半天截断破坏 daily_totals。"""
        day = datetime.now().date() - timedelta(days=max(0, int(days)))
        return f"{day.isoformat()}T00:00:00"

    def optimize_storage(self, rollup_days: int | None = None) -> dict:
        """无损压缩历史冗余存储：去重路径文本、滚卷超期秒桶、合并相邻状态段与重复心跳。

        严格保留所有 19 项已登记指标（含 IR-DER-001 活跃分钟、小时热力图、应用强度、覆盖率）。
        """
        keep_days = DETAIL_ROLLUP_DAYS if rollup_days is None else max(1, int(rollup_days))
        rollup_cutoff = self._midnight_cutoff(keep_days)
        now_iso = datetime.now().isoformat(timespec="seconds")
        summary = {
            "paths_stripped": 0,
            "buckets_removed": 0,
            "legacy_rows_removed": 0,
            "segments_merged": 0,
            "states_pruned": 0,
        }
        conn = self._conn
        try:
            # 1. 先把明细表残留路径回填至 app_paths，再清空明细表重复路径字符串。
            for table, app_col, path_col in (
                ("interaction_buckets", "process_name", "executable_path"),
                ("app_interactions", "app", "path"),
                ("app_usage", "app", "path"),
                ("foreground_intervals", "process_name", "executable_path"),
            ):
                conn.execute(
                    f"INSERT OR IGNORE INTO app_paths(app,path,updated) "
                    f"SELECT {app_col}, MAX({path_col}), ? FROM {table} "
                    f"WHERE {app_col}<>'' AND {path_col}<>'' GROUP BY {app_col}",
                    (now_iso,),
                )
                cur = conn.execute(
                    f"UPDATE {table} SET {path_col}='' WHERE {path_col}<>''"
                )
                summary["paths_stripped"] += max(0, int(cur.rowcount or 0))

            # 2. 先合并 observation_segments 中同日无缝衔接的相邻同状态切片（不桥接任何真实空洞）。
            seg_rows = conn.execute(
                "SELECT component, state, started_at, ended_at, detail, collector_version "
                "FROM observation_segments ORDER BY component, started_at, id"
            ).fetchall()
            if len(seg_rows) > 1:
                merged_segs = []
                for comp, st, s_at, e_at, det, ver in seg_rows:
                    if (
                        merged_segs
                        and merged_segs[-1][0] == comp
                        and merged_segs[-1][1] == st
                        and merged_segs[-1][4] == det
                        and merged_segs[-1][5] == ver
                        and self._segments_contiguous(merged_segs[-1][2], merged_segs[-1][3], s_at, e_at)
                    ):
                        if e_at > merged_segs[-1][3]:
                            merged_segs[-1][3] = e_at
                    else:
                        merged_segs.append([comp, st, s_at, e_at, det, ver])
                if len(merged_segs) < len(seg_rows):
                    conn.execute("DELETE FROM observation_segments")
                    conn.executemany(
                        "INSERT INTO observation_segments("
                        "component,state,started_at,ended_at,detail,collector_version"
                        ") VALUES(?,?,?,?,?,?)",
                        [tuple(r) for r in merged_segs],
                    )
                    summary["segments_merged"] = len(seg_rows) - len(merged_segs)

            # 3. interaction_buckets 超过 rollup_days 的秒级桶无损滚卷为 1 分钟桶。
            #    跳过含健康状态分钟内边界（ss != '00'）的极少数分钟，保证周/月报未验证计数 100% 零漂移。
            conn.execute("CREATE TEMP TABLE IF NOT EXISTS _dr_boundary_mins (min_key TEXT PRIMARY KEY)")
            conn.execute("DELETE FROM _dr_boundary_mins")
            conn.execute(
                "INSERT OR IGNORE INTO _dr_boundary_mins(min_key) "
                "SELECT substr(started_at,1,16) FROM observation_segments "
                "WHERE state='running' AND substr(started_at,18,2)<>'00' "
                "UNION "
                "SELECT substr(ended_at,1,16) FROM observation_segments "
                "WHERE state='running' AND substr(ended_at,18,2)<>'00'"
            )
            bucket_filter = (
                "started_at < ? AND substr(started_at,1,16) NOT IN (SELECT min_key FROM _dr_boundary_mins)"
            )
            has_bucket_rollup = conn.execute(
                f"SELECT 1 FROM interaction_buckets WHERE {bucket_filter} "
                "GROUP BY substr(started_at,1,16), process_name, health_state, collector_version "
                "HAVING COUNT(*) > 1 LIMIT 1",
                (rollup_cutoff,),
            ).fetchone()
            if has_bucket_rollup:
                before_cnt = conn.execute(
                    f"SELECT COUNT(*) FROM interaction_buckets WHERE {bucket_filter}",
                    (rollup_cutoff,),
                ).fetchone()[0]
                merged_buckets = conn.execute(
                    "SELECT MIN(started_at), MAX(ended_at), process_name, '', "
                    "  SUM(keyboard_down_count), SUM(mouse_button_count), SUM(scroll_event_count), "
                    "  collector_version, health_state "
                    f"FROM interaction_buckets WHERE {bucket_filter} "
                    "GROUP BY substr(started_at,1,16), process_name, health_state, collector_version",
                    (rollup_cutoff,),
                ).fetchall()
                conn.execute(
                    f"DELETE FROM interaction_buckets WHERE {bucket_filter}",
                    (rollup_cutoff,),
                )
                conn.executemany(
                    "INSERT INTO interaction_buckets("
                    "started_at,ended_at,process_name,executable_path,"
                    "keyboard_down_count,mouse_button_count,scroll_event_count,"
                    "collector_version,health_state) VALUES(?,?,?,?,?,?,?,?,?)",
                    merged_buckets,
                )
                summary["buckets_removed"] += max(0, before_cnt - len(merged_buckets))
            conn.execute("DROP TABLE IF EXISTS _dr_boundary_mins")

            # 4. keystrokes / mouse_events 超过 rollup_days 的明细滚卷为 1 小时桶（所有查询最细为小时）。
            for table in ("keystrokes", "mouse_events"):
                has_legacy_rollup = conn.execute(
                    f"SELECT 1 FROM {table} WHERE ts < ? "
                    "GROUP BY substr(ts,1,13) HAVING COUNT(*) > 1 LIMIT 1",
                    (rollup_cutoff,),
                ).fetchone()
                if has_legacy_rollup:
                    before_cnt = conn.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE ts < ?",
                        (rollup_cutoff,),
                    ).fetchone()[0]
                    merged_rows = conn.execute(
                        f"SELECT MIN(ts), SUM(count) FROM {table} "
                        "WHERE ts < ? GROUP BY substr(ts,1,13)",
                        (rollup_cutoff,),
                    ).fetchall()
                    conn.execute(f"DELETE FROM {table} WHERE ts < ?", (rollup_cutoff,))
                    conn.executemany(
                        f"INSERT INTO {table}(ts, count) VALUES(?, ?)",
                        merged_rows,
                    )
                    summary["legacy_rows_removed"] += max(0, before_cnt - len(merged_rows))

            # 5. app_interactions：v2 已有分钟级 interaction_buckets 的日期按小时滚卷；
            #    pre-v2 历史日期按分钟滚卷以保持 _active_minutes() 100% 精确。
            first_bucket_row = conn.execute(
                "SELECT MIN(substr(started_at,1,10)) FROM interaction_buckets"
            ).fetchone()
            first_bucket_date = first_bucket_row[0] if first_bucket_row and first_bucket_row[0] else None
            # 5a. v2 区间按小时滚卷
            if first_bucket_date and first_bucket_date < rollup_cutoff:
                v2_lo = f"{first_bucket_date}T00:00:00"
                has_ai_v2 = conn.execute(
                    "SELECT 1 FROM app_interactions WHERE ts >= ? AND ts < ? "
                    "GROUP BY substr(ts,1,13), app HAVING COUNT(*) > 1 LIMIT 1",
                    (v2_lo, rollup_cutoff),
                ).fetchone()
                if has_ai_v2:
                    before_cnt = conn.execute(
                        "SELECT COUNT(*) FROM app_interactions WHERE ts >= ? AND ts < ?",
                        (v2_lo, rollup_cutoff),
                    ).fetchone()[0]
                    merged_ai = conn.execute(
                        "SELECT MIN(ts), app, '', SUM(keyboard), SUM(mouse) "
                        "FROM app_interactions WHERE ts >= ? AND ts < ? "
                        "GROUP BY substr(ts,1,13), app",
                        (v2_lo, rollup_cutoff),
                    ).fetchall()
                    conn.execute(
                        "DELETE FROM app_interactions WHERE ts >= ? AND ts < ?",
                        (v2_lo, rollup_cutoff),
                    )
                    conn.executemany(
                        "INSERT INTO app_interactions(ts,app,path,keyboard,mouse) VALUES(?,?,?,?,?)",
                        merged_ai,
                    )
                    summary["legacy_rows_removed"] += max(0, before_cnt - len(merged_ai))
            # 5b. pre-v2 区间按分钟滚卷
            pre_hi = min(f"{first_bucket_date}T00:00:00", rollup_cutoff) if first_bucket_date else rollup_cutoff
            has_ai_pre = conn.execute(
                "SELECT 1 FROM app_interactions WHERE ts < ? "
                "GROUP BY substr(ts,1,16), app HAVING COUNT(*) > 1 LIMIT 1",
                (pre_hi,),
            ).fetchone()
            if has_ai_pre:
                before_cnt = conn.execute(
                    "SELECT COUNT(*) FROM app_interactions WHERE ts < ?",
                    (pre_hi,),
                ).fetchone()[0]
                merged_pre = conn.execute(
                    "SELECT MIN(ts), app, '', SUM(keyboard), SUM(mouse) "
                    "FROM app_interactions WHERE ts < ? "
                    "GROUP BY substr(ts,1,16), app",
                    (pre_hi,),
                ).fetchall()
                conn.execute("DELETE FROM app_interactions WHERE ts < ?", (pre_hi,))
                conn.executemany(
                    "INSERT INTO app_interactions(ts,app,path,keyboard,mouse) VALUES(?,?,?,?,?)",
                    merged_pre,
                )
                summary["legacy_rows_removed"] += max(0, before_cnt - len(merged_pre))

            # 6. 折叠 collector_states 中连续重复的稳态心跳（保留每次状态跃迁与最新心跳时间）。
            state_rows = conn.execute(
                "SELECT component, state, observed_at, detail, collector_version "
                "FROM collector_states ORDER BY component, id"
            ).fetchall()
            if len(state_rows) > 1:
                pruned_states = []
                for comp, st, obs, det, ver in state_rows:
                    if (
                        pruned_states
                        and pruned_states[-1][0] == comp
                        and pruned_states[-1][1] == st
                        and pruned_states[-1][3] == det
                        and pruned_states[-1][4] == ver
                    ):
                        if obs >= pruned_states[-1][2]:
                            pruned_states[-1][2] = obs
                    else:
                        pruned_states.append([comp, st, obs, det, ver])
                if len(pruned_states) < len(state_rows):
                    conn.execute("DELETE FROM collector_states")
                    conn.executemany(
                        "INSERT INTO collector_states("
                        "component,state,observed_at,detail,collector_version"
                        ") VALUES(?,?,?,?,?)",
                        [tuple(r) for r in pruned_states],
                    )
                    summary["states_pruned"] = len(state_rows) - len(pruned_states)

            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return summary

    def cleanup(self, days: int, hourly_days: int | None = None) -> int:
        """Retain raw detail for hourly_days and aggregates for days.

        Daily totals are materialized first so month/year views and daily
        lists stay complete after raw detail expires. Returns total deleted rows.
        """
        detail_days = max(1, min(int(hourly_days or days), int(days)))
        self.build_daily_totals()
        detail_cutoff = self._midnight_cutoff(detail_days)
        cutoff = self._midnight_cutoff(days)
        state_cutoff = self._midnight_cutoff(COLLECTOR_STATES_RETENTION_DAYS)
        deleted = 0
        for table, column, threshold in (
            ("keystrokes", "ts", detail_cutoff),
            ("mouse_events", "ts", detail_cutoff),
            ("app_interactions", "ts", detail_cutoff),
            ("interaction_buckets", "started_at", detail_cutoff),
            ("app_usage", "start", cutoff),
            ("foreground_intervals", "ended_at", cutoff),
            ("observation_segments", "ended_at", cutoff),
            ("collector_states", "observed_at", state_cutoff),
        ):
            cursor = self._conn.execute(
                f"DELETE FROM {table} WHERE {column} < ?", (threshold,)
            )
            deleted += max(0, int(cursor.rowcount or 0))
        self._conn.commit()
        opt = self.optimize_storage(rollup_days=min(DETAIL_ROLLUP_DAYS, detail_days))
        deleted += opt["buckets_removed"] + opt["legacy_rows_removed"] + opt["segments_merged"] + opt["states_pruned"]
        return deleted

    def file_size(self) -> int:
        try:
            return self._path.stat().st_size
        except OSError:
            return 0

    def compact(self) -> dict:
        """Optimize redundant historical rows, VACUUM, truncate WAL, and trim SQLite cache."""
        import gc
        summary = self.optimize_storage()
        self._conn.execute("VACUUM")
        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self._conn.execute("PRAGMA shrink_memory")
        self._conn.commit()
        gc.collect()
        return summary
