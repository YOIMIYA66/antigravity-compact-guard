<div align="center">
  <img src="./assets/logo.svg" width="128" height="128" alt="Compact Guard Logo" />
  <h1>Compact Guard</h1>
  <p><strong>Google Antigravity 零注入、零封号风险、全自定义上下文甜品点护航插件</strong></p>

  <p>
    <a href="./README.md">English</a> ·
    <a href="#工作原理架构图">架构图</a> ·
    <a href="#实测默认阈值说明">实测默认值</a> ·
    <a href="#双插件协同对比">双插件对比</a> ·
    <a href="#一分钟安装">快速安装</a> ·
    <a href="#自定义配置4-层持久优先级">自定义配置</a> ·
    <a href="#可视化设置面板mcp-app-v180">可视化设置面板</a>
  </p>

  <p>
    <a href="https://github.com/YOIMIYA66/antigravity-compact-guard/actions/workflows/ci.yml">CI</a> ·
    <code>0 Token 注入</code> ·
    <code>零封号风险（官方 Hooks）</code> ·
    <code>App · CLI · Web · Mobile</code> ·
    <code>Python 3 零依赖</code> ·
    <code>MIT</code>
  </p>
</div>

---

## 为什么需要 Compact Guard？

在 **Google Antigravity** 的 512K 长上下文开发场景中，官方内置自动压缩要等到 **`~495k–512k`（`~97%`）** 才触发。拖到这么晚才压缩，会带来三大额度黑洞：

1. **长停顿冷读重创额度**：上下文超过 `250k–300k` 后，离开 `5–10` 分钟（等外部 Code Review 或切换账号）导致 KV Prompt Cache 过期，一次冷读就可能白烧大量额度。
2. **过度连续压缩导致底座膨胀**：单会话原地连续压缩 `5+` 次后，摘要底座会滚雪球膨胀。
3. **App 桌面端没有自定义压缩阈值滑块**：无法像 Antigravity CLI 那样用 `AGY_CLI_AUTO_COMPACT_OVERRIDE` 自定义红线。

**Compact Guard v1.8.0** 用纯官方合规 Hook 监测当前会话真实上下文占用，在 **桌面端 App、CLI 以及 Remote Control（网页端 / 手机端）** 同步弹出可自定义的零注入提醒卡片（默认附带 10 格可视化进度条，并可选系统原生桌面 Toast 通知）——覆盖 **甜品区（`48%`）**、**硬上限（`62%`）**、**会话老化交接（`4` 次压缩）**、**高上下文冷读诊断（`>= 180K` 且命中 `< 20%`）**、**切号冷读智能保护** 与 **换模型冷读智能保护（`35%`）**。

> 如希望桌面端同时具备 **失焦等待 + 五重安全闸门自动 `/compact`**，可搭配姊妹插件 **[Auto-Compact](https://github.com/YOIMIYA66/antigravity-auto-compact)**（`48%` 提前提醒 → `55%` 自动压缩 → `62%` 红线兜底，双插件自动去重不叠卡片）。

---

## 工作原理架构图

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./assets/architecture-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="./assets/architecture-light.svg" />
  <img src="./assets/architecture-light.svg" alt="Compact Guard v1.8.0 零注入架构图" width="100%" />
</picture>

---

## v1.8.0 重点升级

- **增量 Token 节省 ROI 引擎**：`--doctor` 以严格只读方式扫描本地 `conversations/*.db`，按 `7D` / `30D` / `lifetime` 窗口输出 `tokenSavingsSummary` 双指标——`grossInputAvoided`（避免的上下文载荷）与 `netUncachedEquivSaved`（扣除压缩重建与调用成本后的未缓存等效净节省），并通过加锁且原子写入的增量缓存 `.agy_token_savings_cache.json`（`schemaVersion: 1`，mtime + size 失效、自动清理已删除 DB）复用扫描结果；`evaluate_hook()` 从不调用该引擎，Hook 耗时保持不变。
- **5 类缓存未命中归因**：`cacheMissAttribution` 将未缓存输入归因到 `newContent`、`compactionRebuild`、`modelSwitch`、`accountSwitch` 与 `idleTtlOrCold`，展示调用次数、未缓存 Token 数与占比，并附带 `guardedEvents` 计数与 `estimatedColdReadTokensGuarded`。
- **诊断面板一致性与快速保存**：新增 **压缩 ROI 与预估节省 Token** 卡片（`7D` / `30D` / `全部` 窗口切换）、**缓存未命中归因（5 类根因）** 占比条与复制诊断行，完整 EN/ZH 对齐；`get_settings(includeDoctor=false)` 仍返回 `tokenSavingsSummary: null`，快速保存零数据库扫描。

---

## v1.6.3 重点升级

- **快速保存与懒加载诊断**：可视化设置面板改用 `save_settings(includeDoctor=false)` 即时保存，保留内存中的诊断数据，并在切换到诊断标签页或点击刷新时通过 `get_settings(includeDoctor=true)` 懒加载完整 `--doctor` 诊断。
- **设置面板细节打磨**：重复点击 `+ Claude` / `+ Gemini` 预设会滚动聚焦到已有规则并提示「该模型规则已存在」，不再生成无效的 `claude-2` 规则；按模型 `idleColdReadMode` 改为继承全局/仅提示/分档拦截/关闭下拉框；`account_switch` 与 `idle_cold_read` 实时预览按草稿阈值动态推导一致的示例占比；`COMPACT_GUARD_LANG` 等纯外观环境变量不再点亮诊断页警告红点。
- **同步 Auto-Compact v1.7.2 双插件协同**：诊断页本地化展示 `dual_plugin_idle_cold_read_conflict` 健康告警与 `lastCallTsProbe` 探针，并纳入 Wave 1 的严重级别去重、`/handoff` 豁免与 Hook 启动提速。

---

## v1.6.2 重点升级

- **补丁发布**：修复可视化设置面板侧边栏中隐藏标签页仍拦截点击的问题，并将 Antigravity 插件页元信息/徽章栏压缩为紧凑单行（同步 Auto-Compact v1.7.1 双插件协同）。

---

## v1.6.1 重点升级

- **核心加固**：`_FileLock` 增加令牌校验（获取时关闭文件描述符，彻底消除 Windows 残留锁的忙等循环）、只读 SQLite `sqlite_master` 探测与 `immutable=1` 回退、日志轮转 `logHeaderHash` 配合 1 MiB 增量读取上限与 72 小时 TTL。
- **UI 与无障碍**：修复闲置冷读徽章状态（`idle_blocked` / `idle_advised` / `suppressed_by_switch`）以及深色模式危险按钮的 WCAG AA 对比度。
- **与 Auto-Compact v1.7.2 全面协同**：共享 `.agy_handoff_*` 原子抢占、共享 `.agy_toast_dedup.json`（`\x00` 哈希一致）、双向 5 秒通知去重、`PLUGIN_DATA` 墓碑标记、`idleMinutes` 历史遥测，以及双插件守卫冲突 `--doctor` 健康告警。

---

## v1.6.0 重点回顾

- **长时闲置 / KV 缓存 TTL 冷读守卫（`idleColdReadMinutes` / `idleColdReadMode` / `idleColdReadThreshold`）**：默认关闭（`0` 分钟，零侵入），开启后在离开高上下文会话超过设定分钟数返回时提前提醒或单次软拦截，支持按模型覆盖（例如给 Claude 设为 `5` 分钟）、`/compact` 永久豁免以及与 Auto-Compact 的 `.agy_idle_cold_*.claim` 原子互斥协同。
- **轻量化事件历史统计 & `--doctor` 健康告警**：内置严格脱敏的 20 条本地事件环形记录（`.compact_guard_history.json`）与收益统计条（提醒/冷读拦截/交接次数），并在 `--doctor` 与诊断页展示 6 项可操作配置健康告警（`healthWarnings`）。
- **可视化设置面板 v1.6.0 交互升级**：上下文标尺支持 `200K | 512K | 1M` 多窗口实时切换、切号守卫 3 档流程可视化条、6 档草稿实时联动预览（含 `idle_cold_read`）、标签页未保存红/黄点提示、最近会话 `Warm`/`Cold` 缓存健康徽章、一键复制脱敏诊断报告、一键在侧边栏打开配置文件，以及快速保存选项。
- **延续 v1.5.1 基建**：精准 `steps.metadata` 解析、严格只读 `--doctor` 72h 缓存回退、Hook 懒加载提速、WCAG AA 对比度与自定义主题同步、CI 内联 JS 语法门禁。
- **4 种可自定义提醒样式（`noticeStyle`，默认 `"card"`）**：
  - **`card`** *（默认）*：基于原生 GitHub Alert Callout（`[!TIP]` / `[!WARNING]` / `[!IMPORTANT]` / `[!NOTE]`）的 2 行彩色边框卡片，自带 10 格 Unicode 进度条（`▰▰▰▰▰▱▱▱▱▱`），在 Antigravity 桌面端、网页端和手机端均清晰醒目。
  - **`compact`**：超精简 1 行引用胶囊（`> 🟢 ...`），最适合 CLI TUI 或极简偏好用户。
  - **`detailed`**：经典多行详细说明格式。
  - **`off`**：静默关闭聊天内联卡片（不注入步骤，但仍更新状态并可照常触发系统桌面 Toast）。
- **可选系统原生桌面 Toast 通知（`desktopToast`，默认 `false`）**：100% Python 标准库异步非阻塞派发，原生支持 **Windows**（`ToastNotificationManager`）、**macOS**（`osascript`）与 **Linux**（`notify-send`）；可搭配 `noticeStyle=off` 实现零干扰纯弹窗提醒。
- **延续 v1.2 核心基建**：UTF-8 / ASCII 安全编解码（彻底兼容 Windows `cp936` 与 Web/Mobile Remote Control）、高上下文冷读诊断、4 层配置 + `thresholdsByModel`、与 **[Auto-Compact](https://github.com/YOIMIYA66/antigravity-auto-compact)** 双插件自动去重、内置 Skill 与 `--doctor` 一键体检。

---

## 切号冷读智能保护

切换 Google 账号后，Antigravity 会重新发送完整对话，高上下文场景下会触发昂贵的 KV 缓存冷读。Compact Guard 通过只读本地 `language_server.log` 中的 `[auth-login] ... attempt=N done` 日志行实现**零隐私**切号检测（仅本地读取，不接触凭据、不联网），并将最近一次切号事件缓存 **72 小时**，在重启或日志轮转导致日志无记录时自动回退复用。

分档 `PreInvocation` 保护策略（`accountSwitchGuard` 默认 `"guard"`，`accountSwitchThreshold` 默认 `"40%"`）：

- **`< 40%`**：放行发送，并展示低上下文提示卡片。
- **`40%–62%`**：每次切号仅软拦截一次并提示 `/compact`；重新发送或执行 `/compact` 即可继续。
- **`>= 62%`（硬上限）或 `>= 4` 次压缩**：触发交接软拦截，建议开新会话。
- **`/compact` 始终豁免**：永远不会被拦截或提示，一条命令即可恢复。
- 模式：`guard`（分档保护）、`advise`（仅提示、从不拦截）、`off`（关闭）。
- 按模型覆盖：`thresholdsByModel` 支持 `accountSwitchThreshold`。
- 双插件协同：通过 `O_CREAT | O_EXCL` 原子抢占标记与 Auto-Compact 无竞态协同，避免同一轮切号被两个插件重复拦截或重复通知。

---

## 可视化设置面板（MCP App v1.8.0）

无需命令行，直接在 Antigravity App 内可视化配置全部选项。Compact Guard 内置零依赖 Antigravity MCP App（`mcp_config.json` + `scripts/settings_mcp.py` + `assets/settings-ui.html`）：

- **打开方式**：
  1. 左侧栏 **Plugins** 全屏视图（`global` 入口），
  2. 侧边面板 **`+` 菜单** / **Overview > Plugins**（`aux_pane` 入口），
  3. 插件详情页 **Suggested Prompts** 快捷指令：**Open Compact Guard visual settings panel**（`open_settings`）。
- **可配置内容**：
  - `noticeStyle`（`card` / `compact` / `detailed` / `off`）并带**七档交互式实时预览**（`sweet_spot` / `hard_ceiling` / `cold_miss` / `handoff` / `account_switch` / `model_switch` / `idle_cold_read`）与实时 `guard` / `advise` 模式切换，与后端实际输出保持一致；
  - `desktopToast` 开关与一键**发送测试通知**；
  - `language`（`auto` / `client` / `zh` / `en`）；
  - 全部上下文阈值（`sweetSpot`、`hardCeiling`、`resetBelow`、`maxCompactionsBeforeHandoff`、`hardBrake` / `hardBrakeAt`、`coldMiss*`），输入时实时显示 512K 窗口下的换算徽章与防重叠错位标尺；
  - **切号冷读智能保护**（`accountSwitchGuard` 模式切换、`accountSwitchThreshold` 快捷预设）；
  - **换模型冷读智能保护**（`modelSwitchGuard` 模式切换、`modelSwitchThreshold` 快捷预设 `20%` / `25%` / `35%` / `150K`）；
  - **长时闲置 / KV 缓存 TTL 冷读守卫**（`idleColdReadMinutes`、`idleColdReadMode`、`idleColdReadThreshold`）；
  - 按模型覆盖 `thresholdsByModel`（含 `accountSwitchThreshold`、`modelSwitchGuard`、`modelSwitchThreshold`、`idleColdReadMinutes`、`idleColdReadMode`、`idleColdReadThreshold`）；
  - 实时 `--doctor` 诊断（姊妹插件 Auto-Compact 检测、当前生效配置层级、近期会话指标、最近切号探针、切号/换模型动作徽章、`modelSwitchStatus`、`idleColdReadStatus`、20 条 `recentHistory`、`tokenSavingsSummary` ROI（`7D` / `30D` / `全部` 窗口）、5 类 `cacheMissAttribution` 与 `healthWarnings`）。
- **仅应用可见工具**：`open_settings` 对模型与 UI 入口可见；`get_settings`、`save_settings`、`reset_settings`、`test_toast` 均使用 `"visibility": ["app"]`，在 Antigravity App 中对模型隐藏。保存时会严格校验所有值并原子写入 `~/.gemini/config/compact-guard.json`。
- **零外部依赖**：UI 为单个自包含 HTML 文件，MCP 服务端仅用 Python 3 标准库（复用 `compact_guard.py` 的配置与阈值解析逻辑），`scripts/mcp_launcher.mjs` 仅用 Node.js 内置模块（自动回退到 Antigravity 内置 Node 运行时）。
- **希望完全不启动 MCP 进程？** 仅禁用设置服务即可：`agy mcp disable compact-guard_settings`，`hooks.json` + `scripts/compact_guard.py` 的 Hook 功能 100% 保持原样。

---

## 核心安全承诺

| 承诺 | 技术实现 |
| :--- | :--- |
| **零 Token 注入（不打断缓存）** | 基于官方 `PreInvocation` Hook 的 `systemMessage: ""` + `metadata.user_markdown`，提醒卡片**仅对你可见，模型侧收到 `0` 额外 Token**，**100% 保护 KV Prompt Cache**。 |
| **零封号 / 零合规风险** | 100% 遵循官方 `hooks.json` 规范，仅严格只读（`?mode=ro`）本地 SQLite。**零联网、零未公开 RPC、零模拟按键/DOM 注入、零修改客户端、零接触凭据**。 |
| **全端同步（App / CLI / Web / Mobile）** | `user_markdown` 步骤写入本地轨迹后，通过 Remote Control 原生同步至 **网页端与手机端 App**。*（注：纯云端 Remote Agents 运行在 Google 云端 VM，不会自动加载你本机未同步的插件。）* |
| **全自定义不写死（升级不丢失）** | 支持**百分比（`"48%"`）或精确 Token 数（`"260K"`、`"0.3M"`、`260000`）**、`null`/`"off"` 关闭任意档位、项目级配置与按模型覆盖。 |
| **零第三方依赖 & 永不阻断** | 纯 Python 3 标准库实现，只读查询 `< 5ms`，异常自动 fail-open 返回 `{}`。 |

---

## 双插件协同对比

| 能力维度 | **Compact Guard**（本插件） | **Auto-Compact**（[姊妹插件](https://github.com/YOIMIYA66/antigravity-auto-compact)） |
| :--- | :---: | :---: |
| **模型侧 Token 注入** | `0` tokens | `0` tokens |
| **合规与风控等级** | 零风险（纯官方只读提醒） | 极低风险（官方 Hook + 本地系统按键） |
| **桌面端 App / CLI** | 原生内联提醒卡片 | 五重安全闸门自动 `/compact` + 跳过卡片 |
| **网页端 / 手机端 Remote Control** | 完整同步内联提醒卡片 | 桌面最小化时安全礼让并弹出 0-Token 卡片 |
| **多会话后台队列（默认 `1800s`）** | 无需等待（回合开始即提示） | 切回对应标签页即无感触发，绝不抢焦点 |
| **切号冷读守卫 & 可视化面板** | 内置（零隐私本地日志 + MCP 设置面板） | 内置（同架构，双插件原子互斥不重复拦截） |
| **高上下文冷读诊断（`>=180K`）** | 内置（`coldMissEnabled`） | 由 Compact Guard 负责 |
| **双插件卡片去重** | 自动识别 Auto-Compact 状态 | 自动识别 Compact Guard 状态 |
| **推荐协同配置** | `sweetSpot: 48%`、`hardCeiling: 62%` | `trigger: 55%`、`cooldown: 900s`、`minCalls: 12` |

---

## 实测默认阈值说明

内置默认阈值基于 **47 个真实 512K 顶级开发会话（15,799 次模型调用、141 次压缩、500 次冷读）** 的反事实回放校准：
* 低于 `220k`（`43%`）：约 `12–16` 分钟就压一次，打断心流且过早耗尽摘要寿命。
* **`48%`（512K 约 `246k`）作为默认 `sweetSpot`**：相比拖到 `480k` 可省约 **`30%`** 输入消耗，同时单周期稳定工作 ~51–54 次调用（约 19–20 分钟活跃开发），适合节点顺手压缩或长停顿前预压缩。
* **`62%`（512K 约 `317k`）作为默认 `hardCeiling`**：卡在 `280k–300k` 成本拐点之后，防止继续滚雪球。

所有数值仅作为默认存在，随时可按个人习惯自由调整。

---

## 一分钟安装

### Windows (PowerShell)

```powershell
git clone https://github.com/YOIMIYA66/antigravity-compact-guard.git "$env:USERPROFILE\.gemini\config\plugins\compact-guard"
```

### macOS / Linux

```bash
git clone https://github.com/YOIMIYA66/antigravity-compact-guard.git ~/.gemini/config/plugins/compact-guard
```

---

## 自定义配置（4 层持久优先级）

配置按 4 层优先级生效（高优先级覆盖低优先级）：
1. **环境变量**（如 `COMPACT_GUARD_SWEET_SPOT=260K`）
2. **个人持久配置文件**（`~/.gemini/config/compact-guard.json`，**`git pull` 升级插件不会覆盖**）
3. **项目级配置文件**（`<项目根目录>/.agents/compact-guard.json`）
4. **插件内置默认**（`config.json`）

`thresholdsByModel` 会在上述基础上按当前模型名（不区分大小写、最长子串优先）进行模型级覆盖。

### 一条命令体检 / 查看 / 修改 / 重置配置

```bash
# 一键全面体检（配置层级、换算阈值、姊妹插件检测、近期活跃会话指标、idleColdReadStatus、recentHistory、healthWarnings）
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --doctor

# 查看当前生效配置（及 512K 窗口下的换算值）
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --show

# 切换提醒样式（card | compact | detailed | off）或开启原生桌面 Toast 弹窗
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set noticeStyle=compact
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set noticeStyle=off --set desktopToast=true

# 自由使用百分比或具体 Token 数修改（自动保存到 ~/.gemini/config/compact-guard.json）
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set sweetSpot=260K --set hardCeiling=330K
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set coldMissMinTokens=200K --set maxCompactionsBeforeHandoff=5

# 切号冷读智能保护
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set accountSwitchGuard=guard --set accountSwitchThreshold=40%

# 长时闲置 / KV 缓存 TTL 冷读守卫（0 分钟为关闭，支持按模型覆盖）
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set idleColdReadMinutes=15 --set idleColdReadMode=advise --set idleColdReadThreshold=35%

# 按模型设置差异化阈值
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set 'thresholdsByModel={"claude":{"sweetSpot":"55%","hardCeiling":"72%","idleColdReadMinutes":5,"idleColdReadMode":"guard"},"gemini":{"accountSwitchThreshold":"28%","idleColdReadThreshold":"40%"}}'

# 关闭某一档提醒，或一键恢复实测默认
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set hardCeiling=off
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --reset
```

### 默认 `config.json`

```json
{
  "sweetSpot": "48%",
  "hardCeiling": "62%",
  "resetBelow": "25%",
  "maxCompactionsBeforeHandoff": 4,
  "skipSubagents": true,
  "language": "auto",
  "noticeStyle": "card",
  "desktopToast": false,
  "hardBrake": false,
  "hardBrakeAt": "70%",
  "deduplicateWithAutoCompact": true,
  "coldMissEnabled": true,
  "coldMissMinTokens": "180K",
  "coldMissMaxHitPct": 20,
  "accountSwitchGuard": "guard",
  "accountSwitchThreshold": "40%",
  "idleColdReadMinutes": 0,
  "idleColdReadMode": "advise",
  "idleColdReadThreshold": "35%",
  "thresholdsByModel": {}
}
```

| 配置项 | 环境变量覆盖 | 默认值 | 支持格式 |
| :--- | :--- | :---: | :--- |
| `sweetSpot` | `COMPACT_GUARD_SWEET_SPOT` | `"48%"` | 百分比（`"48%"`/`48`）、Token 数（`"250K"`/`"0.3M"`/`250000`）或 `null`/`"off"` |
| `hardCeiling` | `COMPACT_GUARD_HARD_CEILING` | `"62%"` | 同上 |
| `resetBelow` | `COMPACT_GUARD_RESET_BELOW` | `"25%"` | 同上 |
| `maxCompactionsBeforeHandoff` | `COMPACT_GUARD_MAX_COMPACTIONS` | `4` | 整数（`0` 表示关闭老化提醒） |
| `coldMissEnabled` | `COMPACT_GUARD_COLD_MISS_ENABLED` | `true` | `true` / `false` |
| `coldMissMinTokens` | `COMPACT_GUARD_COLD_MISS_MIN_TOKENS` | `"180K"` | 百分比、Token 数或 `null`/`"off"` |
| `coldMissMaxHitPct` | `COMPACT_GUARD_COLD_MISS_MAX_HIT_PCT` | `20` | 数值（`0–100`） |
| `accountSwitchGuard` | `COMPACT_GUARD_ACCOUNT_SWITCH_GUARD` | `"guard"` | `"guard"` / `"advise"` / `"off"` |
| `accountSwitchThreshold` | `COMPACT_GUARD_ACCOUNT_SWITCH_THRESHOLD` | `"40%"` | 百分比、Token 数或 `null`/`"off"` |
| `idleColdReadMinutes` | `COMPACT_GUARD_IDLE_COLD_READ_MINUTES` | `0` | 整数 `0–1440`（`0` / `"off"` 关闭） |
| `idleColdReadMode` | `COMPACT_GUARD_IDLE_COLD_READ_MODE` | `"advise"` | `"advise"` / `"guard"` / `"off"` |
| `idleColdReadThreshold` | `COMPACT_GUARD_IDLE_COLD_READ_THRESHOLD` | `"35%"` | 百分比、Token 数或 `null`/`"off"` |
| `deduplicateWithAutoCompact` | `COMPACT_GUARD_DEDUPLICATE_WITH_AUTO_COMPACT` | `true` | `true` / `false` |
| `thresholdsByModel` | `COMPACT_GUARD_THRESHOLDS_BY_MODEL` | `{}` | 模型子串 → 阈值覆盖映射（JSON 对象，支持 `idleColdReadMinutes`、`idleColdReadThreshold` 与 `idleColdReadMode`） |
| `skipSubagents` | `COMPACT_GUARD_SKIP_SUBAGENTS` | `true` | `true` / `false` |
| `language` | `COMPACT_GUARD_LANG` | `"auto"` | `"auto"`（会话粘性对话检测，中性输入回退客户端语言）/ `"client"`（跟随 Antigravity 客户端语言）/ `"zh"` / `"en"` |
| `noticeStyle` | `COMPACT_GUARD_NOTICE_STYLE` | `"card"` | `"card"` / `"compact"` / `"detailed"` / `"off"` |
| `desktopToast` | `COMPACT_GUARD_DESKTOP_TOAST` | `false` | `true` / `false`（系统原生桌面 Toast 通知） |
| `hardBrake` | `COMPACT_GUARD_HARD_BRAKE` | `false` | 可选单次硬刹车开关 |
| `hardBrakeAt` | `COMPACT_GUARD_HARD_BRAKE_AT` | `"70%"` | 百分比、Token 数或 `null`/`"off"` |

> **运行时与路径环境变量**：`COMPACT_GUARD_CONFIG`（自定义用户配置 JSON 路径）、`COMPACT_GUARD_LS_LOG_PATH`（自定义 `language_server.log` 路径）、`COMPACT_GUARD_PYTHON`（`mcp_launcher.mjs` 指定 Python 解释器）、`COMPACT_GUARD_UI_HTML`（`settings_mcp.py` 自定义设置面板 HTML 路径），以及可选的 `PLUGIN_DATA/config.json`（位于项目 `.agents/compact-guard.json` 与用户 `~/.gemini/config/compact-guard.json` 之间）。

---

## 运行测试

```bash
python -m unittest discover -s tests -v
```

---

## 开源协议

[MIT](./LICENSE) © 2026 YOIMIYA66
