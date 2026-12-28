<div align="center">
  <img src="./assets/logo.svg" width="128" height="128" alt="Compact Guard Logo" />
  <h1>Compact Guard</h1>
  <p><strong>Google Antigravity 零注入、零封号风险的上下文甜品点护航插件</strong></p>

  <p>
    <a href="./README.md">English</a> ·
    <a href="#为什么需要-compact-guard">为什么需要？</a> ·
    <a href="#核心安全承诺">核心承诺</a> ·
    <a href="#一分钟安装">快速安装</a> ·
    <a href="#自定义配置">自定义配置</a>
  </p>

  <p>
    <img src="https://img.shields.io/badge/模型_Token_注入-0_tokens-10B981?style=flat-square" alt="0 Token 注入" />
    <img src="https://img.shields.io/badge/封号风险-零风险_(纯官方_Hooks)-38BDF8?style=flat-square" alt="零封号风险" />
    <img src="https://img.shields.io/badge/运行依赖-仅_Python_3_标准库-6366F1?style=flat-square" alt="零依赖" />
    <img src="https://img.shields.io/badge/License-MIT-F59E0B?style=flat-square" alt="MIT License" />
  </p>
</div>

---

## 为什么需要 Compact Guard？

在 **Google Antigravity** 的 512K 长上下文开发场景中，官方内置的自动压缩要等到 **`~495k–512k`（`~97%`）** 才会触发。拖到这么晚才压缩，会带来三个隐性额度黑洞：

1. **长停顿冷读重创额度**：当上下文超过 `200k–300k` 后，只要离开超过 `5–10` 分钟（例如等待外部 Code Review 或临时切换账号），服务端 KV Prompt Cache 过期概率飙升至 `50%`，一次重读就可能白烧大量额度。
2. **过度连续压缩导致底座膨胀**：单会话原地连续压缩 `5+` 次后，摘要底座会从 `~32k` 滚雪球膨胀到 `55k+`，越压越贵。
3. **App 桌面端没有自定义压缩阈值滑块**：不同于 Antigravity CLI（支持 `AGY_CLI_AUTO_COMPACT_OVERRIDE`），桌面端 App 目前无法直接设定自定义自动压缩红线。

**Compact Guard** 通过纯本地、纯官方合规的 Antigravity Lifecycle Hook，实时监测当前会话的真实上下文占用与累计压缩次数，在恰好进入 **`/compact` 甜品区（`45%`，512K 窗口下约 `230k`）**、**硬上限红线（`59%`，约 `300k`）** 以及 **长会话老化节点（累计压缩 `≥ 4` 次）** 时，用极简的行内卡片各提醒你 **1 次**。

---

## 核心安全承诺

| 承诺 | 技术实现 |
| :--- | :--- |
| **零 Token 注入（不打断缓存）** | 基于官方 `PreInvocation` Hook 的 `systemMessage.metadata.user_markdown` 字段，并将 `systemMessage` 保持为空字符串 `""`。提醒卡片**只渲染在你的界面里，模型侧收到的额外 Token 数为 `0`**，**100% 保护 KV Prompt Cache 命中率**。 |
| **零封号 / 零合规风险** | 100% 遵循官方 `hooks.json` 插件规范，仅以严格只读模式（`?mode=ro`）读取本地 SQLite 会话统计。**零联网、零调用未公开内部 RPC、零模拟鼠标键盘/DOM 注入、零修改客户端文件、零接触账号凭据**。 |
| **不刷屏、不频繁压缩** | 仅在每轮对话起点（`invocationNum == 0`）检测，自动跳过子 Agent 会话；状态持久化于当前会话的 `scratch/` 目录，**每个压缩周期内每档最多提醒 1 次**，执行 `/compact` 回落至 `25%` 以下自动重置。 |
| **零第三方依赖 & 永不阻断** | 纯 Python 3 标准库实现（`sqlite3` + 内置轻量 Protobuf 解析），只读查询 `< 5ms`（整次 Hook 约 `0.1s`）；任何异常自动静默放行（返回 `{}`），绝不卡死正常对话。 |
| **中英双语自适应** | 默认 `"language": "auto"`，根据你的输入自动切换中文或英文卡片，也可手动锁定 `"zh"` 或 `"en"`。 |

---

## 实际界面效果

当上下文首次迈入 **`45%`**（512K 窗口下约 `230k`）时，界面会为你渲染一条清爽的行内提示（模型侧完全不可见）：

> **[Compact Guard] 已进入 `/compact` 甜品区间**
> - 当前上下文：`238.4k / 512k`（**47%**）· 缓存命中 `96.2%` · 已压缩 `1` 次
> - 建议在当前小节点完成后执行 `/compact <下一步指令>`；若即将离开超过 `5–10` 分钟（等待外部审核或换号），现在压缩最省额度。（零 Token 注入，不影响模型缓存）

当上下文继续增长到 **`59%`**（约 `300k`）或单会话累计压缩达到 **`4` 次** 时，分别触发 1 次高优提醒，提示立即 `/compact` 或做一次干净的 `handoff` 开新会话。

---

## 为什么不“静默自动替你点 `/compact`”？

Antigravity 桌面端 App 目前的官方 Hook 与本地 `ConversationService` 均未开放触发压缩的接口。市面上任何尝试用 UI 自动化脚本模拟按键、注入 Electron DOM 或调用未公开内部接口的做法，不仅会在客户端更新后崩溃，还可能触发反滥用风控。**Compact Guard 坚持 100% 走官方文档化接口，把“绝对安全、不封号、零缓存损耗”放在第一位。**

> **如果你同时使用 Antigravity CLI（`agy` v1.5.15+）：**
> CLI 端官方已原生提供零风险的自动压缩阈值环境变量：
> ```bash
> export AGY_CLI_AUTO_COMPACT_OVERRIDE=240K   # 也支持百分比，如 48%
> ```
> **最佳实践**：CLI 端配 `AGY_CLI_AUTO_COMPACT_OVERRIDE=240K`，桌面端 App 装 **Compact Guard**！

---

## 一分钟安装

### 环境要求

- **Google Antigravity**（App / CLI / IDE）
- 系统 `PATH` 中有 **Python 3.8+**（`python`、`python3` 或 Windows `py -3` 均可；无需 `pip install` 任何依赖）

### Windows (PowerShell)

```powershell
git clone https://github.com/YOIMIYA66/antigravity-compact-guard.git "$env:USERPROFILE\.gemini\config\plugins\compact-guard"
```

### macOS / Linux

```bash
git clone https://github.com/YOIMIYA66/antigravity-compact-guard.git ~/.gemini/config/plugins/compact-guard
```

安装完成后，Antigravity 会自动发现 `~/.gemini/config/plugins/compact-guard`。你也可以在 **Plugins → Installed → Compact Guard** 中随时一键开关（若桌面端列表尚未刷新，重启或刷新界面即可看到）。

---

## 自定义配置

直接修改插件目录下的 `config.json`，或通过环境变量覆盖：

```json
{
  "sweetSpotPct": 45,
  "hardCeilingPct": 59,
  "resetBelowPct": 25,
  "maxCompactionsBeforeHandoff": 4,
  "skipSubagents": true,
  "language": "auto",
  "hardBrake": false,
  "hardBrakePct": 65
}
```

| 配置项 | 环境变量覆盖 | 默认值 | 说明 |
| :--- | :--- | :---: | :--- |
| `sweetSpotPct` | `COMPACT_GUARD_SWEET_SPOT_PCT` | `45` | 甜品点温和提醒阈值（512K 窗口约 `230k`）。 |
| `hardCeilingPct` | `COMPACT_GUARD_HARD_CEILING_PCT` | `59` | 硬上限强提醒阈值（512K 窗口约 `300k`）。 |
| `resetBelowPct` | `COMPACT_GUARD_RESET_BELOW_PCT` | `25` | 压缩后上下文低于此比例时自动重置本周期提醒。 |
| `maxCompactionsBeforeHandoff` | `COMPACT_GUARD_MAX_COMPACTIONS` | `4` | 累计压缩达到该次数后建议做 `handoff` 开新对话。 |
| `skipSubagents` | `COMPACT_GUARD_SKIP_SUBAGENTS` | `true` | 自动跳过子 Agent 会话（`nesting_depth > 0`）。 |
| `language` | `COMPACT_GUARD_LANG` | `"auto"` | `"auto"` 自动识别中英文，也可固定 `"zh"` 或 `"en"`。 |
| `hardBrake` | `COMPACT_GUARD_HARD_BRAKE` | `false` | 可选硬刹车模式：开启后达到 `hardBrakePct` 会拦截 **1 次**发送提醒你先压缩，再次发送即自动放行。 |
| `hardBrakePct` | `COMPACT_GUARD_HARD_BRAKE_PCT` | `65` | 可选硬刹车阈值（512K 窗口约 `333k`）。 |

---

## 运行测试

```bash
python -m unittest discover -s tests -v
```

---

## 开源协议

[MIT](./LICENSE) © 2026 YOIMIYA66
