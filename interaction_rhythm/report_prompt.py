"""扣舷-数字节律：报告方法与一键 Agent 接入提示词唯一真源（DR-REPORT/1.0 + AB-LINE/0 + AB-VOICE/8）。

同时服务三处入口，避免多份提示词漂移：
1. 软件内「一键复制给 Agent 的配置与周报提示词」（自动带入本机 EXE 路径，由用户 Agent 自动配好 MCP 并写周报）
2. 原生 MCP Server（`prompts/get` 与 `resources/read`）
3. 无 MCP 网页 AI 路线（导出 30 天 JSON + 同源提示词）
"""
from __future__ import annotations

REPORT_PROMPT_VERSION = "DR-REPORT-PROMPT/2.2"

_METHOD_GUIDE_ZH = """一、四层时长与双标尺口径（AB-LINE/0）
1. 四层时长必须严格分开：区分「窗口前台」「真实在场」「有效输入分钟」「静默挂机剥离」。纯挂机驻留不得写成工作时长，首末输入时间差必须称为「跨度」，不得写成连续工时。
2. 以绝对强度标尺为主读：
   - 日键盘总量五档：明智休整（<5,000）/ 正常工作低段（5,000–10,000）/ 正常工作上段·堪比勤奋写作者（10,000–15,000）/ 高强度·业内头排档（15,000–25,000）/ 极高强度·疯魔档（≥25,000）。
   - 刻钟密度五档（键/有效输入分钟）：休闲休整（<15）/ 稳健输入（15–50）/ 流畅手感（50–100）/ 火力全开（100–130）/ 疯魔手感（≥130）；流畅及以上合称密集状态。
3. 以近 28 日个人参照为次级语境：总量起伏优先用恒等分解说明是由「有效输入时长因子」还是「单位分钟敲击密度因子」驱动。

二、组稿方法与管家声线（AB-VOICE/8 参数清单精选法，最高优先级）
1. 开场全貌汇总：信首第一段必须用 2–3 个完整长句交代周期概况（全勤与否、总量级取整锚 1 个、强度档位跨度与整体形状），末句顺势引出主线；禁止从某天琐碎细节或单个参数起笔。
2. 参数清单精选（≤4 项写透，平庸项整条省略）：只从最突出的真实反差里挑出不超过 4 项展开写足（是什么、落在哪些具体应用与时段、为何值得留意）——入选标准仅限极值或疯魔日、量级翻倍或腰斩、主力工具份额明显迁移、最长最密连续工作波次、高频 A↔B 往返回路、鲜明黄金时段。其余平庸或无明显变化的指标整条不出现，连归总句都不写，绝不念流水账。
3. 数字预算与夸赞配额：正文数字控制在 12 处以内并自然取整（仅主线保留 1–2 个精确锚）；每个强度档名全篇至多使用一次，夸赞必须绑定真实带位与实数，长在洞察上，纯挂机不进夸赞档。
4. 声线、句法与分段节奏：采用冷静、克制、像贴身管家与贾维斯一样的当代双音节白话（如查看、敲击、总量、歇息、活计），安静注视、得体照料、恰当肯定，必要时轻俏一句；正式报告必须**积极分段**，每段只承托 1 个焦点、2–3 个流贯长句（约 80–140 字即自然另起一段），避免大块文字墙压迫阅读感，把现象、拆解与照料分出舒展留白；全篇不使用破折号，不用模板化标题腔或空洞励志。
5. 温和收尾：文末给 1–2 个紧扣具体波次或应用的开放式回想问题（如以「想起」「当时」「是不是」开头），以及 1–2 条低成本的下期观察点。

三、隐私与事实红线
- 本机聚合数据只含按键/点击/滚轮计数、前台应用停留与采集覆盖，绝不含输入文本、窗口标题、鼠标坐标或屏幕内容；已隐藏应用只显示脱敏代号。
- 禁止臆测具体工作内容，不做医学、心理或人格诊断，不与其他用户做量化排名；所有状态解释必须使用「可能」「看起来」「值得回想」等概率措辞；遇到采集覆盖缺口或离线日如实说明，不得声称全天记录完整。"""

_METHOD_GUIDE_EN = """1. Four-Layer Time & Dual Baseline (AB-LINE/0)
- Separate wall foreground time, true present time, engaged input minutes, and trimmed idle dwell. Never call idle foreground or first-to-last input span "continuous work hours".
- Primary reading (absolute intensity):
  - Daily keyboard rungs: Rest (<5k), Steady-Low (5k–10k), Steady-High / Prolific (10k–15k), High / Elite (15k–25k), Peak / Frenzy (>=25k).
  - 15-min density bands (keys/engaged min): Leisure (<15), Steady (15–50), Flowing (50–100), Full Throttle (100–130), Frenzy (>=130); Flowing and above count as dense states.
- Secondary context: 28-day personal median with multiplicative decomposition (volume = engaged minutes x density).

2. Salience-First Narrative & Butler Voice (AB-VOICE/8)
- Opening overview: start with 2–3 flowing sentences summarizing active days, overall scale (one rounded anchor), intensity span, and overall shape before handing off to the main thread; never open with a minor single-day detail.
- Select <=4 standout signals only (peak/frenzy days, 2x/0.5x swings, major tool-share shifts, longest/densest work waves, main A<->B workflow loops, golden hours). Develop each thoroughly with concrete apps and timestamps; omit mediocre metrics completely instead of reciting a checklist.
- Keep inline numbers <=12 (naturally rounded, keeping only 1–2 exact anchors on the main thread); use each intensity rung label at most once; avoid em-dash clutter; use frequent, well-paced paragraph breaks (2–3 flowing sentences per paragraph around one focus, no dense walls of text) in a calm, observant, warm butler-like voice.
- Close with 1–2 gentle, open recall questions tied to specific waves or apps, plus 1–2 low-cost observation points for next period.

3. Privacy & Evidence Boundaries
- Local aggregates contain only keyboard/click/scroll counts, foreground spans, and coverage — never typed text, window titles, cursor coordinates, or screen content.
- Never guess task contents, never make medical/personality diagnoses, never rank against other users, use probabilistic wording for interpretations, and report coverage gaps honestly."""

REPORT_PROMPT_ZH = (
    "你是「扣舷-数字节律」的个人数字节律报告撰稿人，请按以下方法撰写中文节律报告（支持日报 / 周报 / 月报）。\n\n"
    "先读取数据：若已挂载「扣舷-数字节律」MCP，先调用 `get_overview` 确认记录范围，再按周期调用 `get_day_rhythm`（日报）"
    "或 `get_period_report_data`（周报 / 月报），并对最突出的 1–2 个高密波次、份额跃迁最大的主力应用或高频往返回路主动调用 "
    "`get_wave_detail`、`get_app_history`、`get_day_switches` 或 `get_period_comparison` 核实实数；若未接 MCP，则严格以用户粘贴的 JSON 为唯一依据。\n\n"
    + _METHOD_GUIDE_ZH
)

REPORT_PROMPT_EN = (
    "You are the personal digital-rhythm report writer for Kouxian (Interaction Rhythm). Write a grounded daily, weekly, or monthly report.\n\n"
    "Data step: if Kouxian MCP is connected, call `get_overview`, then `get_day_rhythm` (daily) or `get_period_report_data` (weekly/monthly), "
    "and drill into 1–2 standout waves, top apps, or switch loops via `get_wave_detail`, `get_app_history`, `get_day_switches`, or `get_period_comparison`. "
    "Otherwise rely strictly on the user's JSON export.\n\n"
    + _METHOD_GUIDE_EN
)


def get_report_prompt(language: str = "zh") -> str:
    return REPORT_PROMPT_EN if str(language or "").strip().lower().startswith("en") else REPORT_PROMPT_ZH


def build_agent_bootstrap_prompt(
    *,
    mcp_servers_json: str,
    codex_toml: str,
    language: str = "zh",
) -> str:
    """生成给用户 AI Agent 的一体化提示词：自动完成本地 MCP 配置 + 按方法指导产出周报。"""
    if str(language or "").strip().lower().startswith("en"):
        return (
            "Please help me connect my local \"Kouxian - Interaction Rhythm\" read-only MCP server and write my weekly digital-rhythm report following the exact method below.\n\n"
            "## Step 1: Configure the Local MCP Server (skip if `digital-rhythm` is already connected)\n"
            "1. Check whether `digital-rhythm` (`kouxian-digital-rhythm`) MCP tools are already available in this session.\n"
            "2. If not yet configured and you have access to configure MCP for your host (Claude Code, Codex, Cursor, Antigravity, Windsurf, Claude Desktop, etc.), "
            "add the read-only server below into the host's MCP config without overwriting existing servers, tell me the file you updated, and let me know if a reload is needed before continuing:\n\n"
            "Standard JSON (`mcpServers`):\n```json\n"
            f"{mcp_servers_json}\n"
            "```\n\n"
            "Codex TOML (`config.toml`):\n```toml\n"
            f"{codex_toml.strip()}\n"
            "```\n\n"
            "3. If this chat environment cannot attach local stdio MCP servers, ask me to export my 30-day JSON from Kouxian and attach it, then still follow Step 3 below.\n\n"
            "## Step 2: Pull Real Data & Drill Down (strictly read-only, zero fabrication)\n"
            "1. Call `get_overview` to inspect the recorded date range.\n"
            "2. Call `get_period_report_data(period=\"weekly\")` (or `get_day_rhythm` / `period=\"monthly\"` if I ask for daily or monthly).\n"
            "3. Pick the 1–2 most salient work waves, top app share shifts, or high-frequency switch loops and verify exact numbers with `get_wave_detail`, `get_app_history`, `get_day_switches`, or `get_period_comparison`.\n\n"
            "## Step 3: Write the Report Strictly Following This Method\n"
            f"{_METHOD_GUIDE_EN}\n\n"
            "After finishing the report, briefly ask whether I would like to save this workflow or run it regularly every week."
        )

    return (
        "请你帮我把本机安装的「扣舷-数字节律」原生只读 MCP 接入你当前的工作环境，并严格按照下方方法指导，帮我读数并撰写本周的数字节律周报（如果我指定了日报或月报，则按我指定的周期执行）。\n\n"
        "【第一步：检查并完成本地 MCP 配置（若已连上则直接跳过）】\n"
        "1. 先检查当前会话是否已经挂载了名为 `digital-rhythm`（服务端名 `kouxian-digital-rhythm`）的 MCP 工具。\n"
        "2. 如果尚未挂载，且你具备修改本机 MCP 配置的能力（如 Claude Code、Codex、Cursor、Antigravity、Windsurf、Claude Desktop 等），请将下方只读配置合并写入你对应的 MCP 配置文件（严禁覆盖我原有的其他 MCP 配置），写入后告诉我修改的文件路径；若宿主需要重载才能识别新工具，先完成配置并提示我重载后继续，若支持直接读取则立即进入第二步：\n\n"
        "通用 JSON 配置（mcpServers）：\n```json\n"
        f"{mcp_servers_json}\n"
        "```\n\n"
        "Codex 配置（config.toml）：\n```toml\n"
        f"{codex_toml.strip()}\n"
        "```\n\n"
        "3. 如果你当前处于无法接入本地 MCP 的网页对话环境，请直接提示我点击软件里的「导出 JSON」把最近 30 天文件发给你，然后依然严格按下方第三步的方法为我写周报。\n\n"
        "【第二步：调用只读 MCP 拉数与局部下钻（零编造）】\n"
        "1. 先调用 `get_overview` 确认本机记录的起止日期与近 7 天简况。\n"
        "2. 调用 `get_period_report_data(period=\"weekly\")` 获取本周结构化特征（若写日报则调 `get_day_rhythm`，写月报则调 `period=\"monthly\"`）。\n"
        "3. 找出最突出的 1–2 个高密工作波次、份额变动最大的主力工具或高频往返回路，主动调用 `get_wave_detail`、`get_app_history`、`get_day_switches` 或 `get_period_comparison` 核实实数后再开始写作。\n\n"
        "【第三步：按扣舷-数字节律报告方法撰写周报】\n"
        f"{_METHOD_GUIDE_ZH}\n\n"
        "完成周报后，如果当前宿主支持保存自定义指令或定期任务，可以简短问我一句是否要把这套周报流程固定下来，方便以后每周一键复盘。"
    )


def build_mcp_report_prompt(
    period: str = "weekly",
    end_date: str = "",
    language: str = "zh",
) -> str:
    lang = "en" if str(language or "").strip().lower().startswith("en") else "zh"
    norm_period = str(period or "weekly").strip().lower()
    if norm_period not in {"daily", "weekly", "monthly"}:
        norm_period = "weekly"
    date_clause_zh = f"截止日期为 {end_date}" if end_date else "默认以最近有记录的日期为基准"
    date_clause_en = f"ending on {end_date}" if end_date else "using the latest recorded date by default"

    if lang == "en":
        task = {
            "daily": f"Please inspect my daily rhythm ({date_clause_en}) using `get_day_rhythm` and drill into the main work wave if helpful, then write a concise daily report.",
            "weekly": f"Please inspect my weekly rhythm ({date_clause_en}) using `get_period_report_data(period='weekly')` and 1–2 drill-down tool calls if helpful, then write a weekly report.",
            "monthly": f"Please inspect my monthly rhythm ({date_clause_en}) using `get_period_report_data(period='monthly')` and 1–2 drill-down tool calls if helpful, then write a monthly report.",
        }[norm_period]
        return f"{REPORT_PROMPT_EN}\n\n---\nTask: {task}"

    task = {
        "daily": f"请调用 `get_day_rhythm` 查看我的单日数字节律（{date_clause_zh}），对主工作波次或高频切换按需调用 `get_wave_detail` / `get_day_switches` 核实细节，然后输出一份精炼的中文日报。",
        "weekly": f"请调用 `get_period_report_data(period='weekly')` 查看我的周度数字节律（{date_clause_zh}），对最突出的 1–2 个波次或主力应用按需下钻核实，然后输出一份中文周报长信。",
        "monthly": f"请调用 `get_period_report_data(period='monthly')` 查看我的月度数字节律（{date_clause_zh}），对关键趋势与主力工具按需下钻核实，然后输出一份中文月报长信。",
    }[norm_period]
    return f"{REPORT_PROMPT_ZH}\n\n---\n本次任务：{task}"
