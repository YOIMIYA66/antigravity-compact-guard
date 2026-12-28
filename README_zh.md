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
    <a href="#自定义配置4-层持久优先级">自定义配置</a>
  </p>

  <p>
    <a href="https://github.com/YOIMIYA66/antigravity-compact-guard/actions/workflows/ci.yml"><img src="https://github.com/YOIMIYA66/antigravity-compact-guard/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
    <img src="https://img.shields.io/badge/模型_Token_注入-0_tokens-10B981?style=flat-square" alt="0 Token 注入" />
    <img src="https://img.shields.io/badge/封号风险-零风险_(纯官方_Hooks)-38BDF8?style=flat-square" alt="零封号风险" />
    <img src="https://img.shields.io/badge/多端同步-App_%C2%B7_CLI_%C2%B7_Web_%C2%B7_Mobile-8B5CF6?style=flat-square" alt="多端同步" />
    <img src="https://img.shields.io/badge/运行依赖-仅_Python_3_标准库-6366F1?style=flat-square" alt="零依赖" />
    <img src="https://img.shields.io/badge/License-MIT-F59E0B?style=flat-square" alt="MIT License" />
  </p>
</div>

---

## 为什么需要 Compact Guard？

在 **Google Antigravity** 的 512K 长上下文开发场景中，官方内置自动压缩要等到 **`~495k–512k`（`~97%`）** 才触发。拖到这么晚才压缩，会带来三大额度黑洞：

1. **长停顿冷读重创额度**：上下文超过 `250k–300k` 后，离开 `5–10` 分钟（等外部 Code Review 或切换账号）导致 KV Prompt Cache 过期，一次冷读就可能白烧大量额度。
2. **过度连续压缩导致底座膨胀**：单会话原地连续压缩 `5+` 次后，摘要底座会滚雪球膨胀。
3. **App 桌面端没有自定义压缩阈值滑块**：无法像 Antigravity CLI 那样用 `AGY_CLI_AUTO_COMPACT_OVERRIDE` 自定义红线。

**Compact Guard v1.2** 用纯官方合规 Hook 监测当前会话真实上下文占用，在 **桌面端 App、CLI 以及 Remote Control（网页端 / 手机端）** 同步弹出零注入提醒卡片——覆盖 **甜品区（`48%`）**、**硬上限（`62%`）**、**会话老化交接（`4` 次压缩）** 与 **高上下文冷读诊断（`>= 180K` 且命中 `< 20%`）**。

> 如希望桌面端同时具备 **失焦等待 + 五重安全闸门自动 `/compact`**，可搭配姊妹插件 **[Auto-Compact](https://github.com/YOIMIYA66/antigravity-auto-compact)**（`48%` 提前提醒 → `55%` 自动压缩 → `62%` 红线兜底，双插件自动去重不叠卡片）。

---

## 工作原理架构图

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="./assets/architecture-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="./assets/architecture-light.svg" />
  <img src="./assets/architecture-light.svg" alt="Compact Guard v1.2 零注入架构图" width="100%" />
</picture>

---

## v1.2.0 重点升级

- **彻底修复 Windows 中文代码页（`cp936`）导致提醒不弹出的问题（桌面端 / 网页端 / 手机端全端生效）**：Hook 输入严格按 UTF-8 字节解码，输出严格采用 ASCII 转义 JSON（`ensure_ascii=True`），彻底消除 Go `protojson` 的 `invalid UTF-8 in string` 静默丢弃问题。
- **高上下文冷读诊断（`coldMissEnabled`）**：在 `>= 180K` 且缓存命中率 `< 20%`（自动排除刚压缩后的摘要重建）时发出 0-Token 诊断提醒，提示未来长停顿 / 换号前先 `/compact`。
- **4 层配置 + 按模型差异化阈值（`thresholdsByModel`）**：新增项目级 `.agents/compact-guard.json` 以及按模型名子串匹配阈值（例如为 `Claude` 与 `Gemini` 分别设定不同甜品点）。
- **双插件智能去重**：与 **[Auto-Compact](https://github.com/YOIMIYA66/antigravity-auto-compact)** 同装时自动协同，绝不重复弹出两张 `handoff` 或红线卡片。
- **内置 Skill 与 `--doctor` 一键体检**：安装即可在对话中直接查看/调整配置，支持 `--doctor` 一次性检查配置层级、姊妹插件状态与所有近期活跃会话指标。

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
| **切窗失焦自动等待（`180s`）** | 无需等待（回合开始即提示） | 切回当前标签页即无感触发，绝不抢焦点 |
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
# 一键全面体检（配置层级、换算阈值、姊妹插件检测、近期活跃会话实时指标）
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --doctor

# 查看当前生效配置（及 512K 窗口下的换算值）
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --show

# 自由使用百分比或具体 Token 数修改（自动保存到 ~/.gemini/config/compact-guard.json）
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set sweetSpot=260K --set hardCeiling=330K
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set coldMissMinTokens=200K --set maxCompactionsBeforeHandoff=5

# 按模型设置差异化阈值
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set 'thresholdsByModel={"claude":{"sweetSpot":"55%","hardCeiling":"72%"}}'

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
  "hardBrake": false,
  "hardBrakeAt": "70%",
  "deduplicateWithAutoCompact": true,
  "coldMissEnabled": true,
  "coldMissMinTokens": "180K",
  "coldMissMaxHitPct": 20,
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
| `deduplicateWithAutoCompact` | `COMPACT_GUARD_DEDUPLICATE` | `true` | `true` / `false` |
| `thresholdsByModel` | — | `{}` | 模型子串 → 阈值覆盖映射（JSON 对象） |
| `skipSubagents` | `COMPACT_GUARD_SKIP_SUBAGENTS` | `true` | `true` / `false` |
| `language` | `COMPACT_GUARD_LANG` | `"auto"` | `"auto"` / `"zh"` / `"en"` |
| `hardBrake` | `COMPACT_GUARD_HARD_BRAKE` | `false` | 可选单次硬刹车开关 |
| `hardBrakeAt` | `COMPACT_GUARD_HARD_BRAKE_AT` | `"70%"` | 百分比、Token 数或 `null`/`"off"` |

---

## 运行测试

```bash
python -m unittest discover -s tests -v
```

---

## 开源协议

[MIT](./LICENSE) © 2026 YOIMIYA66
