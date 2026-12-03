"""扣舷-数字节律全局配置。"""
import os

APP_NAME = "扣舷-数字节律"
APP_ICON_TEXT = "律"
APP_VERSION = "0.3.0"
APP_VERSION_EPOCH = 2
DATA_SCHEMA_VERSION = 2
APP_MUTEX_NAME = os.getenv("INTERACTION_RHYTHM_MUTEX_NAME", r"Local\Kouxian.DigitalRhythm.SingleInstance")

PORT = int(os.getenv("INTERACTION_RHYTHM_PORT", "19023"))
POLL_INTERVAL = 0.5
BATCH_INTERVAL = 1
SYSTEM_STATE_POLL_INTERVAL = 2.0
# 方案 A：关闭独立 UI 窗口后先热隐藏保活 5 分钟（秒开零闪烁），超时自动退出彻底归还 WebView2 内存。
UI_WINDOW_IDLE_EXIT_SECONDS = int(os.getenv("INTERACTION_RHYTHM_UI_IDLE_EXIT_SECONDS", "300"))
DB_RETENTION_DAYS = int(os.getenv("INTERACTION_RHYTHM_RETENTION_DAYS", "3650"))
HEATMAP_DAYS = 6
HOURLY_RETENTION_DAYS = int(os.getenv("INTERACTION_RHYTHM_HOURLY_RETENTION_DAYS", "180"))
DETAIL_ROLLUP_DAYS = int(os.getenv("INTERACTION_RHYTHM_ROLLUP_DAYS", "2"))
COLLECTOR_STATES_RETENTION_DAYS = int(
    os.getenv("INTERACTION_RHYTHM_COLLECTOR_STATES_RETENTION_DAYS", "90")
)

# Frameless mode uses the custom titlebar drag bridge. Flip this to False
# if a Windows/WebView2 update ever regresses dragging behavior.
BORDERLESS_WINDOW = True
BORDERLESS_DRAG_SELECTOR = ".window-drag"

# Public builds have no automatic binary update feed. Updates stay disabled unless
# a distributor supplies an authenticated, compatible manifest explicitly.
UPDATE_MANIFEST_URL = os.getenv("INTERACTION_RHYTHM_UPDATE_URL", "").strip()
UPDATE_CHANNEL = os.getenv("INTERACTION_RHYTHM_UPDATE_CHANNEL", "stable")
UPDATE_TIMEOUT = 20

# GitHub Releases are private. A packaged client therefore must not attempt an
# anonymous manifest request that it cannot authenticate. Internal deployments
# may opt in only when they also provide an authenticated distribution path.
UPDATE_CHECK_ENABLED = os.getenv("INTERACTION_RHYTHM_UPDATE_CHECK_ENABLED", "").strip().lower() in {
    "1", "true", "yes", "on"
}
