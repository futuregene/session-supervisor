# 节流、预算与防误报闸门

> **何时读**：调唤醒频率/预算，或怀疑被限流、被误报刷屏时

本机现取值见 `bin/config.json`（它就是运行时读的那份）与 `.future/memory/instance.md`；
花费实测与字节预算见 `.future/memory/budget.md`。
本文件只讲**机制**：每个闸门拦什么、由谁执行、坏了怎么发现。

**改参数只改 `bin/config.json`**：它就在读它的脚本旁边（`bin/toolpath.py::config_path()`
是唯一拼这个路径的地方）。**每个键都可缺省**——脚本各自带默认值，缺了就用默认；文件里
列出的偏"当前取值清单"，不是"必须存在的契约"。唯一要小心的是 `future_bin`：
写成绝对路径就绑死了这台机器，一般保留 `"future"` 让 `toolpath.py` 去发现。

## 唤醒与发送的闸门

| 项 | 机制 | 位置 |
|---|---|---|
| 扫描间隔 | 无模型调用的巡检循环 | `config.scan_interval_seconds`、`bin/watchd.sh` |
| **`resync_gap_seconds` 必须明显大于扫描间隔** | 否则每轮都被判成"停机后第一轮"，`scan.py` 只放行 high（`failed_run`/`run_error`/`approval_pending`/`stalled`），`awaiting_user`/`new_session`/`external` 等全部静默丢弃。间隔 30 s 时 300 s 阈值有 10 倍余量；间隔调到 300 s 就必须同时抬阈值（现为 900 s） | `config.resync_gap_seconds`、`bin/scan.py` 的 `resync` 判定 |
| 事件唤醒最小间隔 | 一个事件唤醒后，下一轮至少隔这么久 | `config.min_wake_gap_seconds` |
| 唤醒上限 | 每小时/每天封顶，超出即 suppressed 并记日志 | `config.max_wakes_per_hour/day`、`bin/decide.py` |
| high/medium 事件 | **新**事件（`has_new_pending`）立刻唤醒，只受最小间隔约束 | `bin/decide.py`、`NOTIFY_PRIORITY` |
| **同一批 high/medium 一直没被 ack** | **退避重试**，不是每 `min_wake_gap_seconds` 醒一次：首次重试 `event_rewake_minutes`（15 分钟），之后翻倍，封顶 `event_rewake_max_minutes`（1 小时）；出现新 id 立刻回到快路径。连续次数记在 `state/pending_seen.json` 的 `eventStaleStreak`，pending 清空即归零 | `config.event_rewake_minutes/max_minutes`、`bin/decide.py` |
| **事件所属会话正在跑** | **不作为唤醒理由**：`awaiting_user` 的前提（已停下等回复）在用户回一句后就失效，此刻也发不出消息（只会排队）。事件**不 ack、留在 pending**，会话空闲后下一轮照常唤醒 | `bin/decide.py` 的 `session_states()`、`config.max_status_checks_per_cycle` |
| **事件所属会话已经不存在** | **ack 掉、不唤醒**：`session retention = delete` 的定时任务一轮跑完即删会话，而它在删掉前几秒已经发过 `awaiting_user`；那轮本身由任务台账（`taskruns.py`）看着。事件进 `handled.jsonl`（可审计），日志写明会话数与 id | `bin/decide.py` 的 `session_states()`、`bin/selftest_decide.py` |
| low 事件 | 只有**新** low 事件才唤醒（`has_new_pending`），另受抖动闸限制，最坏延迟 `config.low_wake_minutes` | `bin/decide.py`、`bin/selftest_decide.py` |
| **用户正在这条会话里连续对话** | `awaiting_user` 且 `questionLike=false`、该会话在 `active_user_quiet_minutes` 内有 ≥ `active_user_min_run` 次 `completed` run → **ack 掉、不唤醒**（事件进 `handled.jsonl`，日志写明原因与 run 数）；**提问一律不抑制** | `bin/decide.py` 的 `active_user_suppressed()`、`config.active_user_quiet_minutes/min_run` |
| **会话自声明空转** | 事件 `priority=low` + `questionLike` 恰为 `false` + 会话最后一条写了 `[supervisor:idle]`（扫描器因此给事件加 `idleDeclared`）→ **ack 掉、不唤醒**（进 `handled.jsonl`，日志写 `self-declared-idle`）；三者缺一即照旧唤醒 | `bin/decide.py` 的 `self_declared_idle()`、`bin/scan.py::declared_idle`、`config.idle_declared_suppress` |
| 心跳 | **空闲不发**、**没有新事件也不发**：`pending` 里出现上次唤醒未见过的 id 才唤醒 | `config.skip_idle_heartbeat`、`has_new_pending()` |
| 存活响声 | 即使一直没有新事件，也每隔 `liveness_minutes` 醒一次，避免长静默变成失联 | `config.liveness_minutes` |
| 单回合外发 | 会话数与工具调用数双上限 | `prompts/turn.md`、`config.max_messages_per_turn` |
| 同会话外发 | 时间窗与每日上限，`bin/guard.py` 计数 | `config.max_messages_per_session_*` |
| 扫描深度预算 | 每轮最多深查若干会话，超出 deferred 到下一轮（deferred 的会话不在下一轮被"陈旧"闸门误杀） | `config.max_deep_checks_per_scan`、`bin/scan.py` |
| 熔断 | 存在 `state/PAUSE` 即不唤醒、不自动批准 | `touch state/PAUSE`（删掉即恢复） |

## 为什么 low 噪音不再买得到价值

每条 `awaiting_user` 都是**新 id**，所以「这条会话停下了」在 `has_new_pending` 眼里永远是新闻；而用户
正在那条会话里一问一答时，被叫起来的一轮只能得出「没有待答问题、不介入」——**唤醒买到零信息，却照样
付一个 run**。判据用现有信号区分「他在对话」与「他走开了、只剩一条旧 run」：`questionLike` 为假（不是在
问他要决定）**且**该会话在 `active_user_quiet_minutes`（默认 30）内有 `active_user_min_run`（默认 2）
次 `completed` run。命中则 ack（落 `inbox/handled.jsonl`，可事后审计）并在 `logs/decide.log` 写明看到的
run 数，不唤醒。

- **`questionLike` 为真、或字段缺失 → 一律不抑制**：他真在问的时候叫醒我是这条规则存在的理由；
  字段读不到是「未知」，不能当「没在问」。

## 一条事件指向一个已消失的会话

`session retention = delete` 的任务（本部署多数定时任务如此）跑完就把会话删掉，而删掉前几秒它已经
发出过一条 `awaiting_user`。醒来一看是 `Session not found`，只能手打一个 ack——实测一夜间四条这样的事件各买
了一次空转的唤醒。

判据不是猜名字，而是**问一句还在不在**：`session status` 回 rc≠0 且输出里有 `not found` ⇒ 这条会话没了，
事件无法被回答也无处推进 ⇒ ack 退休（落 `handled.jsonl`）并记日志。

- **不可读 ≠ 不存在**：`agent.sock` 连不上之类的 rc≠0 仍然照旧唤醒。读不到状态时保持警觉是安全方向，
  把一次 agent 抖动变成静默才是危险的那边。
- 这条与「用户正在对话」不同：那条的前提是会话还活着并在等他，这条的前提是会话已经没了。
- run 数靠一次 `transcript --runs` 加（必要时）一次尾部条目（`--truncate 1`，只读时间戳与 run id），
  同样受 `max_status_checks_per_cycle` 约束；超出上限的会话照旧唤醒。
- 任一阈值设 0 = 关掉这条抑制。行为钉在 `bin/selftest_decide.py`，接线（配置键、`questionLike`
  的来源、用 `inbox.ack` 退役）钉在 `bin/selfcheck.py`。

## goal worker 的两道豁免

| 开关 | 作用 | 行为 |
|---|---|---|
| `relay_skip_goal_sessions` | **发送**闸 | `bin/send.py` 拒发到 `future goal` 拉起的 worker（退出码 4）；supervisor 会话始终豁免 |
| `scan_skip_goal_sessions` | **唤醒**闸 | `bin/scan.py` 直接跳过（不产事件、不唤醒），跳过名单写进 `logs/scan.log` |

**注意这是真节流**：worker 卡死也不会再被发现。判定同在 `bin/goal_sessions.py`。

## 扫描器的三种"不正常"标记（`scan.py`）

| 标记 | 含义 | 处置 |
|---|---|---|
| `resync` | 停机超过 `resync_gap_seconds` 后的第一轮 | 只报 high，避免恢复瞬间的伪变化刷屏 |
| `bulk` | 一轮内变化比例过半（时间戳批量刷新） | 该轮只报 streaming 中的会话 |
| `degraded` | **会话列表骤降**（比历史峰值少很多），且**保持到列表恢复** | 记警告 + 跳过 state 裁剪；不把"列表缺失"当成"会话消失/新会话"。确认是主动删除后用 `python3 bin/scan.py --adopt-peak` 清除 |

事件侧还有两道闸门：**新鲜度**（会话真实最后活动时间超出 `fresh_window_hours` 的事件不报，时间戳一律以
transcript 末条为准，不用 `updatedAtMs`）与**基线回退**（事件自带时间戳早于上轮扫描 → 视为重置而非新闻）。

> **为什么 `degraded` 必需**：扫描器只对比"它看得见的会话"。agent 少回了会话时，它只是**默默少看一批**，
> 而 `ok=true`——这种失败没有任何别的信号。判定逻辑是纯函数 `scan.list_shrank()`，
> 单测在 `bin/selftest_scan.py`（`selfcheck` 会跑）。

## 手册为什么要放进 system prompt

唤醒卡是**用户消息**，而压缩历史时用户原文永不丢弃，所以每张卡都按原尺寸永久留在上下文里；
system prompt 每个 run 重建、不进历史，只付缓存读。

切换**不由意图决定、由证据决定**：`python3 bin/apply_prompt.py --apply` 先起一个临时金丝雀会话、
往它的 system prompt 注入随机标记、让它复述——模型真的复述出来才算验证通过，写下
`state/append_applied.json`（含 `prompts/append.md` 的 sha256 与二进制版本），然后删掉金丝雀会话。
只有该记录存在、`canary_ok`、且 sha256 与今天的 `prompts/append.md` **逐字节相同**时，
`bin/turn_prompt.py` 才发"极简卡"；其它任何情况（记录缺失/损坏、手册改过、canary 未过）都
**回退为完整消息**（手册 + 卡片）。`bin/ensure_append.py` 由 `bin/wake.sh` 每轮调用，
发现"文件变了、记录没跟上"就自己重跑一次 canary + apply。
回退：`python3 bin/apply_prompt.py --revert`。

## 花钱怎么核（两个数，别混）

- **余额差**是权威：`future account balance` 前后两点相减。不需要估算，也不会因为下面那条而失真。
- **按 run 累加**会**少算**：会话历史一旦原地重置，`agent.sqlite` 里该会话的用量行被删除
  （`transcript.rs` 的 `DELETE FROM runs WHERE session_id=?`），已删会话的用量也随墓碑级联消失。
  所以查总账时先问"这个会话被重置过或被删过吗"，被重置过的会话在 `runs` 表里只剩重置后的部分
  ——**本设施的总管会话就在反复触发它**（`monitor_roll` 每次重置即抹掉自己的用量史），
  因此总管的花费永远只能从累计计数器或余额差读，不能从 `runs` 表还原。
- 会话表里的 `total_cost` 是平台每次请求返回的 `credit_cost` 累加，**可信**，前提是那个会话没被删。

> 别用"token 数 × 单价"去反推总账来替代上面两个数：数值本身算得出，但分摊到哪一轮已经不可知，
> 用它做趋势判断会被重置与删除同时干扰。
- **记账脚本在版本库里**：`bin/balance_log.py`（源）+ `bin/selftest_balance_log.py`；
  `~/.future/bin/balance-log` 只是装好的副本。改完源码跑一次
  `python3 bin/balance_log.py install`，`selfcheck` 会比对两者 sha256，不一致即红——
  一个每天被 08:30 简报调用、又不在版本库里的脚本，坏了唯一的表现是简报里少一节。
