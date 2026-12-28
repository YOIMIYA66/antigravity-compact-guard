<div align="center">
  <img src="./assets/logo.svg" width="128" height="128" alt="Compact Guard Logo" />
  <h1>Compact Guard</h1>
  <p><strong>Google Antigravity 零注入、零封号风险、全自定义上下文甜品点护航插件</strong></p>

  <p>
    <a href="./README.md">English</a> ·
    <a href="#为什么需要-compact-guard">为什么需要？</a> ·
    <a href="#实测默认阈值说明">实测默认值</a> ·
    <a href="#一分钟安装">快速安装</a> ·
    <a href="#自定义配置升级不丢配置">自定义配置</a>
  </p>

  <p>
    <img src="https://img.shields.io/badge/模型_Token_注入-0_tokens-10B981?style=flat-square" alt="0 Token 注入" />
    <img src="https://img.shields.io/badge/封号风险-零风险_(纯官方_Hooks)-38BDF8?style=flat-square" alt="零封号风险" />
    <img src="https://img.shields.io/badge/阈值设置-支持自定义_%25_或_Token-8B5CF6?style=flat-square" alt="自定义阈值" />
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

**Compact Guard** 用纯官方合规 Hook 监测当前会话真实上下文占用，在你设定的甜品区、硬上限和老化节点**各提醒 1 次**——内置基于真实长对话回放校准的默认配置，且**所有阈值均可自由自定义（绝不写死）**。

> 如希望桌面端同时具备 **五重安全闸门自动 `/compact`**，可搭配姊妹插件 **[Auto-Compact](https://github.com/YOIMIYA66/antigravity-auto-compact)**（`48%` 提前提醒 → `55%` 自动压缩 → `62%` 红线兜底）。

---

## 核心安全承诺

| 承诺 | 技术实现 |
| :--- | :--- |
| **零 Token 注入（不打断缓存）** | 基于官方 `PreInvocation` Hook 的 `systemMessage: ""` + `metadata.user_markdown`，提醒卡片**仅对你可见，模型侧收到 `0` 额外 Token**，**100% 保护 KV Prompt Cache**。 |
| **零封号 / 零合规风险** | 100% 遵循官方 `hooks.json` 规范，仅严格只读（`?mode=ro`）本地 SQLite。**零联网、零未公开 RPC、零模拟按键/DOM 注入、零修改客户端、零接触凭据**。 |
| **全自定义不写死（升级不丢失）** | 所有阈值均支持**百分比（`"48%"`）或精确 Token 数（`"260K"`、`"0.3M"`、`260000`）**，填 `null`/`"off"` 可关闭任意一档；个人配置独立存于 `~/.gemini/config/compact-guard.json`，`git pull` 更新插件绝不覆盖。 |
| **不刷屏、不频繁压缩** | 仅在每轮起点（`invocationNum == 0`）运行，自动跳过子 Agent，**每压缩周期内每档最多提醒 1 次**，压缩回落至 `resetBelow` 以下自动重置。 |
| **零第三方依赖 & 永不阻断** | 纯 Python 3 标准库实现，只读查询 `< 5ms`（整次 Hook 约 `0.1s`），异常自动 fail-open 返回 `{}`。 |

---

## 实测默认阈值说明

内置默认阈值基于 **47 个真实 512K 顶级开发会话（15,799 次模型调用、141 次压缩、500 次冷读）** 的反事实回放校准：
* 低于 `220k`（`43%`）：虽然理论输入成本略低，但约 `12–16` 分钟就压一次，打断心流且过早耗尽摘要寿命。
* **`48%`（512K 约 `246k`）作为默认 `sweetSpot`**：相比拖到 `480k` 可省约 **`30%`** 输入消耗，同时单周期可稳定工作 ~51–54 次调用（约 19–20 分钟活跃开发），非常适合作为“节点顺手压缩 / 长停顿前预压缩”的提前提醒。
* **`62%`（512K 约 `317k`）作为默认 `hardCeiling`**：正好卡在 `280k–300k` 成本拐点之后，防止继续滚雪球。

所有数值仅作为默认存在，你可以随时按自己的模型窗口和习惯自由调整。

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

## 自定义配置（升级不丢配置）

配置按 3 层优先级生效（高优先级覆盖低优先级）：
1. **环境变量**（如 `COMPACT_GUARD_SWEET_SPOT=260K`）
2. **个人持久配置文件**（`~/.gemini/config/compact-guard.json`，**`git pull` 升级插件不会覆盖**）
3. **插件内置默认**（`config.json`）

### 一条命令查看 / 修改 / 重置配置

```bash
# 查看当前生效配置（及 512K 窗口下的换算值）
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --show

# 自由使用百分比或具体 Token 数修改（自动保存到 ~/.gemini/config/compact-guard.json）
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set sweetSpot=260K --set hardCeiling=330K
python ~/.gemini/config/plugins/compact-guard/scripts/compact_guard.py --set sweetSpot=50% --set maxCompactionsBeforeHandoff=5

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
  "hardBrakeAt": "70%"
}
```

| 配置项 | 环境变量覆盖 | 默认值 | 支持格式 |
| :--- | :--- | :---: | :--- |
| `sweetSpot` | `COMPACT_GUARD_SWEET_SPOT` | `"48%"` | 百分比（`"48%"`/`48`）、Token 数（`"250K"`/`"0.3M"`/`250000`）或 `null`/`"off"` |
| `hardCeiling` | `COMPACT_GUARD_HARD_CEILING` | `"62%"` | 同上 |
| `resetBelow` | `COMPACT_GUARD_RESET_BELOW` | `"25%"` | 同上 |
| `maxCompactionsBeforeHandoff` | `COMPACT_GUARD_MAX_COMPACTIONS` | `4` | 整数（`0` 表示关闭老化提醒） |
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
