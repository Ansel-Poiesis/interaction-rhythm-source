<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/repo-hero-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/repo-hero-light.svg">
    <img src="docs/assets/repo-hero-light.svg" alt="扣舷-数字节律：看见你的数字手感" width="100%">
  </picture>
</div>

<div align="center">

**Windows 10/11** · **本地优先** · **原生只读 MCP** · **MIT** · **v0.3.0** · by **Ansel**（[keeppoiesis.com](https://keeppoiesis.com/)）

<a href="https://www.bestpractices.dev/projects/16517"><img src="https://www.bestpractices.dev/projects/16517/baseline" alt="OpenSSF Baseline Level 1 badge"></a>

[下载体验](#下载与安装) · [一键接入 AI Agent（MCP）](#10-秒接入你的-ai-agent原生只读-mcp) · [界面预览](#界面预览) · [隐私边界](#隐私与数据边界) · [从源码运行](#从源码运行) · [使用指南](docs/user-guide.md)

</div>

---

**扣舷-数字节律（Digital Rhythm）** 是一款本地优先的 Windows 个人数字节律观察器。它把你每天在电脑前的键盘敲击、鼠标点击、滚轮与前台应用停留整理成可回看的节律线索，并原生内置零依赖只读 **MCP Server**，让你的 AI Agent 直接读取本机聚合特征、撰写克制耐读的数字节律周报。

「扣舷」取意于「扣舷而歌」：不窥探内容，只听见动作留下的轻响。它不给你的效率、健康或人格打分，也不替你上传数据。

| 核心特性 | 设计口径 |
| --- | --- |
| **极低占用后台架构** | 采集守护（`--background`）与桌面窗口（`--ui-window`）进程分离；常驻后台内存约 **45 MB**，关闭窗口先热隐藏保活 5 分钟以实现零闪烁秒开，超时自动销毁归还 WebView2 内存。 |
| **四层时长剥离模型** | 严格区分「窗口前台」「真实在场」「有效输入」「静默挂机剥离」，结合锁屏与息屏感知，不再把挂机驻留误算成连续工时。 |
| **L1/L2/L3 节律引擎** | 自动切分全天连续工作波次、识别应用通道指纹与高频 `A ↔ B` 切换回路，按绝对强度五档与近 28 日乘性分解（时长因子 × 密度因子）定位真实变化。 |
| **原生只读 MCP 接入** | 内置 `InteractionRhythm.exe --mcp`（7 只读工具 / 2 Prompt / 2 Resource），SQLite 以 `mode=ro` 只读直连零写锁，点击「一键复制给 Agent」即可自动配置并写周报。 |

---

## 界面预览

> 以下画面全部基于合成测试数据渲染（`scripts/run_ui_fixture.py`），自动适配 GitHub 浅色 / 深色主题，不含任何真实个人记录。

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/showcase-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/showcase-light.png">
    <img src="docs/assets/showcase-light.png" alt="扣舷-数字节律 界面预览：主面板、原生只读 MCP 与手感回放" width="100%">
  </picture>
</div>

---

## 10 秒接入你的 AI Agent（原生只读 MCP）

无需手工拼接配置路径，也无需额外安装 Node.js 或 Python 运行时。扣舷的 Windows 发行版直接内置零依赖 stdio MCP Server（`InteractionRhythm.exe --mcp`），并把配置指南与完整周报写作方法论收口为一段提示词：

<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/mcp-flow-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/mcp-flow-light.svg">
    <img src="docs/assets/mcp-flow-light.svg" alt="扣舷-数字节律 本地优先 MCP 数据流" width="100%">
  </picture>
</div>

1. 打开扣舷右上角 **设置 → Agent 与周报（MCP）**。
2. 点击 **「一键复制给 Agent」**（提示词自动内嵌你本机的 `InteractionRhythm.exe --mcp` 路径与 `DR-REPORT/1.0 + AB-LINE/0 + AB-VOICE/8` 报告方法）。
3. 直接粘贴发给 **Claude Code / Codex / Cursor / Antigravity / Windsurf / Cherry Studio / Claude Desktop** —— 你的 Agent 会自动合并写入只读 MCP 配置、调用只读工具下钻异常波次，并为你撰写周报；若使用无法挂载本地 MCP 的网页 AI，也可一键导出最近 30 天 JSON 直接分析。

### 开放的 7 个只读 MCP 工具

所有工具均声明 `readOnlyHint: true`，只读打开本机 `data/tracker.db`，严格遵守 `hidden_apps` 脱敏，绝不返回按键正文、窗口标题、坐标或文件路径：

| 工具名 | 作用 |
| --- | --- |
| `get_overview` | 读取数据库起止日期、近 7 日总量与显要信号概览 |
| `get_day_rhythm` | 读取单日四层时长、五档密度分布、全天关键工作波次与切换统计 |
| `get_period_report_data` | 拉取周度 / 月度报告特征包（含 28 日乘性分解与工具份额迁移） |
| `get_wave_detail` | 按时间段下钻特定工作波次的 5 分钟切片、应用分布与短切换回路 |
| `get_app_history` | 追踪单个应用近 N 日的有效时长、键盘总量与密度走势 |
| `get_period_comparison` | 获取近 28 日个人分位基准（全量与同日历组）及最重/最轻日 |
| `get_day_switches` | 查看单日前台切换总数、中位停留与高频 `A ↔ B` 往返回路 |

此外还内置 2 个 MCP Prompt（`write_rhythm_report`、`daily_handfeel_review`）与 2 个只读 Resource（`rhythm://spec/report-prompt`、`rhythm://status/overview`）。

<details>
<summary>手动配置参考（标准 JSON 与 Codex TOML）</summary>

通用 `mcpServers` JSON（Claude Code / Cursor / Antigravity / Windsurf / Claude Desktop）：

```json
{
  "mcpServers": {
    "digital-rhythm": {
      "command": "C:\\Apps\\Kouxian\\InteractionRhythm.exe",
      "args": ["--mcp"]
    }
  }
}
```

Codex `config.toml`：

```toml
[mcp_servers.digital-rhythm]
command = "C:\\Apps\\Kouxian\\InteractionRhythm.exe"
args = ["--mcp"]
```

> 软件内「查看提示词与配置」会自动把上述路径替换为你电脑上的实际安装路径。源码运行时会自动切换为 `python.exe main.py --mcp`。

</details>

<details>
<summary>内置报告方法论摘要（DR-REPORT-PROMPT/2.2）</summary>

- **四层时长与双标尺**：主读采用绝对强度五档（明智休整 `<5k` → 疯魔档 `≥25k`）与刻钟密度五档（休闲 `<15` → 疯魔手感 `≥130` 键/分），次级结合近 28 日个人中位做时长 × 密度乘性分解。
- **显要优先、拒绝流水账**：开场 2–3 句总览全貌，正文仅精选 `≤4` 条真实反差（极值日、主战场份额迁徙、高密波次、高频往返回路），全篇数字控制在 `≤12` 处自然取整。
- **积极分段与温和照料**：每段只承托 1 个焦点、2–3 句舒展分段，冷静克制的管家口吻，文末附 1–2 个开放式回想问句与下周轻观察点，不做效率审判或心理诊断。

</details>

---

## 隐私与数据边界

> 数据默认只留在本机 `data/tracker.db`，无项目自建云端服务器。内置的「应用内 AI 手感回放」仅在你主动填写自己的 API Key 并点击分析时，才向你指定的服务发送白名单聚合摘要。详见 [数据与隐私说明](docs/data-and-privacy.md)。

| 本机记录什么 | 绝不记录什么 |
| --- | --- |
| 每秒聚合的键盘按下、鼠标点击与滚轮**计数** | 具体按下了哪个键或输入的**任何文本内容** |
| 前台应用进程名、停留起止时间与输入归属 | **窗口标题**或浏览器**页面正文** |
| 采集运行、锁屏、息屏、休眠与健康覆盖区间 | **鼠标坐标**、移动轨迹或**屏幕截图** |
| 可选的自定义应用别名与 `hidden_apps` 脱敏清单 | 未经授权的后台上传、云同步或跨用户排名 |

---

## 下载与安装

### 方式一：直接下载 Windows 便携版（推荐）

前往 [GitHub Releases · v0.3.0](https://github.com/Ansel-Poiesis/interaction-rhythm-source/releases/tag/v0.3.0) 下载 `interaction-rhythm-v0.3.0-windows-x64.zip` 与 `SHA256SUMS.txt`：

1. 校验哈希（PowerShell）：
   ```powershell
   Get-FileHash .\interaction-rhythm-v0.3.0-windows-x64.zip -Algorithm SHA256
   ```
2. 解压至任意非临时目录（例如 `C:\Apps\Kouxian\`），双击 `InteractionRhythm.exe` 启动，或双击 `StartHidden.vbs` 静默驻留托盘。
3. **关于 Windows SmartScreen 提示**：本个人开源项目未购买商业代码签名证书，首次运行可能弹出 Windows SmartScreen 提示；你可以在上方核对 SHA-256 哈希，或直接按下方步骤从本仓源码构建。

### 方式二：从源码运行

运行环境需要 **Windows 10/11**、**Python 3.10+**（CI 使用 Python 3.11）与 **Microsoft Edge WebView2 Runtime**：

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-dev.txt

# 隔离开发数据目录启动桌面端（避免与日常数据混用）
$env:INTERACTION_RHYTHM_DATA_DIR = Join-Path $env:TEMP 'digital-rhythm-dev-data'
.\.venv\Scripts\python.exe main.py
```

运行全套自动化测试与静态检查：

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q
.\.venv\Scripts\python.exe -m compileall -q config.py db.py diagnostics.py interaction_rhythm main.py mimo_client.py monitor.py settings.py startup_guard.py stats.py tray.py update_manager.py weekly_report.py window.py
node scripts/check_inline_js.js
node scripts/test_frontend_loading.js
```

更多说明见 [源码构建指南](docs/building-from-source.md) 与 [项目范围说明](docs/project-scope.md)。

---

## 模块地图

| 模块 | 职责 |
| --- | --- |
| `main.py` | 单实例保护、`--background` / `--ui-window` 进程编排与 `--mcp` 入口分发 |
| `monitor.py` | Windows 低级键鼠 Hook、WinEvent 前台跟踪、锁屏/息屏状态监控与批量缓冲 |
| `db.py` | SQLite v2 事实表、只读 URI 模式（`mode=ro`）、2 日明细滚卷与索引化日期查询 |
| `interaction_rhythm/rhythm_analytics.py` | L1/L2 节律引擎（四层时长、工作波次、通道指纹、A↔B 回路、28 日分解） |
| `interaction_rhythm/mcp_server.py` | 零依赖 stdio MCP Server（JSON-RPC 2.0，7 只读工具 / 2 Prompt / 2 Resource） |
| `interaction_rhythm/report_prompt.py` | 一体化 Agent 配置与周报写作提示词单一真源（`DR-REPORT-PROMPT/2.2`） |
| `mimo_client.py` | L3 四工具下钻 AI 回放与数字落地性校验（未填 Key 自动回退本地规则） |
| `static/` | 520px 单栏浅/深色仪表盘、霞鹜文楷字体、12 日缓存预取与 MCP 配置弹层 |

---

## 面向 Agent 的协作与反馈

- **Agent 协作地图**：仓库根目录 [AGENTS.md](AGENTS.md) 列出代码边界、验证命令与安全红线，欢迎人机协同阅读与贡献（详见 [CONTRIBUTING.md](CONTRIBUTING.md)）。
- **报告问题**：功能建议与普通缺陷请提交 [GitHub Issue](https://github.com/Ansel-Poiesis/interaction-rhythm-source/issues)；安全漏洞请走 [私密漏洞报告](https://github.com/Ansel-Poiesis/interaction-rhythm-source/security/advisories/new)。请勿在公开 Issue 中附上个人数据库、日志、截图或 API Key。

## 许可证

本仓库源码与原创文档采用 [MIT License](LICENSE)。内置字体（LXGW WenKai / LXGW WenKai Screen）等第三方组件沿用各自原始许可，详见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。项目名称与品牌标志不授予商标使用权。
