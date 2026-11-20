# 坑 · B · 扫描与事件

> **何时读**：怀疑扫描器报错/误报/漏报时

（分类 B；来由与真实经过见 `.future/memory/`，本文件只留机制）

## 已由 `bin/scan.py` 自己处理，不再展开

这些判据现在都在扫描器里，并有 `bin/selftest_scan.py` 钉住。
文档只留**代码管不了**的部分（下面 B2/B4/B5/B7/B8/B11/B13）。

| 坑 | 现在怎么处理 |
|---|---|
| `updatedAtMs` 被批量刷新 | 事件时间与新鲜度一律取 transcript 末条记录时间；另有 resync / bulk / 新鲜度三道闸 |
| 裸问号误判提问 | `looks_like_question` 只看末尾一段，且要求末行是问句或含短语标记 |
| 去重键含 ordinal 导致同一失败重报 | 去重键改用 **run id**（同一失败实测 4 条 → 1 条） |
| 去重键掺时间戳，同一失败又重报 | `scan.py::event_key(..., stable=True)`：标识（run id）已足够定位事件时，不再把「会话最后活动」掺进去（10-20 实测 11 分钟内 4 条同一 502，每条都触发 high 唤醒） |
| `cancelled` 被算进 `failedRuns` | 失败数改从 run ledger 派生，只认 `failed/error/aborted` |
| 深检预算之外的会话被反复误报 `new_session` | 延迟时即写 `sig`，欠下的公告记进 `pendingNew` |

### B2 冷启动 / 迁移后会一次性吐出全部历史事件
- **对策**：先 `python3 bin/scan.py --baseline` 建基线（可连跑数轮把 deferred 清空），再让守护接管。

### B4 每轮 deep-check 有预算，超出会 deferred
- **表现**：会话多时一轮扫不完，事件分散在多轮才出现。
- **对策**：批量场景连跑 `scan.py`；判断是否清空看 `logs/scan.log` 的 `deferring N sessions` 是否归零。

### B5 判断"这个会话最后的真实活动"用 `--runs`，不要看列表时间
- **对策**：`future session transcript --session <id> --runs` 逐 run 给状态/时长/输入量；
  `--json` 字段名可能变化，解析要防御式（缺字段不要崩）。

### B7 `future run` 不生成标题，但会话名会被另外两处改写
- **表现**：`future session new --name X` 之后名字变成**首条用户消息**，`--name` 丢了（不是模型生成）。
- **成因（三处，只有第三处是模型）**：
  1. **agent 兜底**：`session_name` 为空时用首条用户消息截断当名字；
  2. **桌面端回写**：import 时优先取首条用户消息（前 40 字）并同步回 agent——**只在桌面端在跑时发生**；
  3. **桌面端模型生成**（B8）。
- **对策**：别指望 `--name` 在桌面端开着时存活；名字有语义就事后 `future session set --title`，
  或在 prompt 里把意图写清楚。

### B8 「首答后自动生成标题」只属于桌面端
- **事实**：该功能在桌面端 Tauri 层，不在 agent、也不在 CLI/loop。
  触发条件严格（该 thread 恰好 1 个 run、会话恰好 1 条 user 消息、agent 已空闲），
  用与"重命名对话框"同一个**无工具**生成器，CAS 保证只生成一次；生成与保存都**不**追加消息、**不**压缩上下文。
  开关是桌面设置 `autoTitleFirstTurn`（手机端只是远程改这个**桌面**设置）。
- **`future run` 没有**：CLI 路径从不调用标题生成，唯一入口是手动的 `future session title <id> [--apply]`。
- **`future goal` 没有**：会话标题是显式传的（objective 截断）。（`future loop` 这个组已不存在，改名为 `future goal`。）
- 桌面端**不会**给它只是"导入"的会话生成标题（import 不经过触发点）。

### B11 `session list` 可能只回一部分会话，而扫描器"看不出来"
- **表现**：一次 `session list failed rc=1: Timeout expired` 之后，总数从两百多稳定降到几十，
  且此后每轮都报 `ok=true`。直接跑 `future session list --json` 也回同样少，且不是 cwd 过滤。
- **危害**：不是误报，是**静默漏报**——扫描器只是少看一批，`ok` 仍为 true。
- **对策**：`degraded` 标记——会话数比**历史峰值**少很多时记警告、写进 `state/health.json`
  （`state_snapshot.py` 单列一行），并在该轮**跳过 state 裁剪**，避免"列表缺失"被当成
  "会话消失→重新出现=新会话"。
  **只判"骤降的那一轮"不够**：事故被发现时往往已是"几十比几十"。所以 `state.json` 记历史峰值
  `peakSessions`，只要仍低于峰值的 60% 就一直保持 `degraded`（纯函数 `scan.peak_degraded()`），
  恢复或 `python3 bin/scan.py --adopt-peak`（"这些会话确实是我删的"）才清除。
  判定逻辑是纯函数 `scan.list_shrank()`，单测 `bin/selftest_scan.py`（`selfcheck` 的一环）。
- **仍未做**：为什么 agent 会少回；出现 `degraded` 时先跑
  `future session list --json | jq '.sessions|length'` 与 `ls -la ~/.future/agent/agent.db*` 对照。

### B13 会话数长期低于峰值**不等于** agent 出错——用户会自己在桌面端删会话
- **第一假设是"用户自己删的"**，不是最后一个假设。
- **判据**：三表（`sessions`/`entries`/`runs`）都没有行、且没有孤儿行 ⇒ 更像**应用层删除**；
  真正可疑的是"主行没了但 `entries`/`runs` 还有孤儿行"或"数量抖动/时有时无"。
  桌面端删除走应用库的 outbox 表，处理完即清空，所以事后"什么都没有"是正常的。
- **处置**：确认是用户删的，就 `python3 bin/scan.py --adopt-peak` 更新基线，否则 `DEGRADED`
  会永久刷屏、把真正的事故淹掉。
- **派工单前必须至少有一步能区分"用户删除"与"程序误删"的证据**，否则不要动用"停手/不要重启"这类重话——
  误报的代价（用户额度 + 我的可信度）比漏报更值得防。

### B14 goal 根不在会话 cwd 下的 worker 会被当成普通会话唤醒
- **表现**：验收脚本在 `%TEMP%` 下建 goal 根（`<tmp>/root/registry.json`，worker 的 cwd 是 `<tmp>/cwd`），
  派出的 worker 会话照样进事件、报 `awaiting_user`，把我唤醒——而它是 `future goal` 的 worker，
  按约定**不发消息、也不该唤醒**。
- **原因**：`scan_skip_goal_sessions` 靠 `goal_sessions.objectives()` 找注册表，而它只认
  **会话 cwd 下的 `.future/goal/registry.json`**（外加已登记的 state roots）。root 与 cwd 分离时找不到
  这个 goal，skip 名单里就没有它的 worker。**`FUTURE_GOAL_ROOT` 不参与判定**（worker 自己的 shell 也看不到它——
  shell 运行在常驻 agent 进程下，继承的是 agent 的环境，不是派工者的）。
- **危害**：多花一次唤醒是小事；真正的风险是我按 `awaiting_user` 对一次**验收试验**发出"停手/纠偏"这类重话。
- **对策（临时）**：看到首条 user 文本以 `future_goal_turn_envelope_v0` / `execution: cadence=…` 开头，
  或会话名形如 `acceptance: …`，先 `peek` 确认它是 worker，只记录不介入。
  **（根治）**让 `worker_sessions()` 也认 envelope 里的 goal id 或 `FUTURE_GOAL_ROOT`——改扫描器属本设施自身，走 PR。

### B15 「扫描器在跑」和「扫描器在扫」是两件事：只认收尾行与 state 写入
- **表现**：`logs/scan.log` 每 ~32 秒照旧写两行 `resync scan (gap …)` / `resync detail`，
  `logs/decide.log` 心跳不断，`state/watchd.pid` 里的进程活着，`session list failed` 计数为 0，
  `[blind]` 一行都没有——而**一条事件也没扫出来，一次也没被唤醒**，这个状态持续了 17 小时 41 分。
- **判据（一条命令，不要靠读日志找线索）**：跑一次 `python3 bin/scan.py`，
  ① stdout 末尾必须有 `sessions=… active=… deep=… events=…` 这一行；
  ② `state/state.json` 与 `state/health.json` 的 mtime 必须前进。
  只有 `resync` 两行、mtime 不动 ⇒ 主流程没跑到 `save_json`，扫描器在空转。
  此时 `resync scan …: only urgent events` 的真实含义是**任何事件都不会产生**，
  而不是"只报紧急的那几类"——日志文字与实际行为相反时，以行为为准。
- **为什么既有信号全判"健康"**：`bin/blind.py` 只读 `health.json` 的 `ok` 字段，
  **从不问它是否新鲜**（`have_health()` 把 `ts` 丢掉），一份冻结的 `ok=true` 永远被判健康。
  正确的那条断言在 `bin/liveness.py`（`health.json` 超过 180 秒即 `FAIL scanner`）里，
  **而循环里没人调用它**。单测与 `selfcheck` 也看不见：它们直接调函数，不跑一次 `main()`。
- **成因（一次真实事故）**：一个"降噪"改动把模块级的常量与 `transient_failure()`
  **插进了 `main()` 的函数体中间**：`main()` 到 resync 那两行日志就结束，其后约 360 行
  （`emit()`、逐会话循环、`state["lastScanTs"] = now`、两次 `save_json`、收尾那行日志）
  落在 `transient_failure()` 的 `return` 之后，成了不可达的死代码。
  Python 不报错、退出码 0、`selfcheck` 全绿——**只有端点断言能看见它**。
- **对策**：① 往既有函数里加东西之前先确认落在模块层还是函数体内
  （`grep -n '^def \|^    def '` 看缩进层级，或对目标函数跑 `ast` 取 `end_lineno`）；
  ② 改动扫描器后跑**端点断言**而不是只跑单测：收尾行在、`state.json` 的 mtime 前进；
  ③ 永不把"`logs/scan.log` 有新行"当成"扫描正常"。
- **三道闸（都由 `python3 bin/selfcheck.py` 实际跑）**：
  1. **结构**：`bin/selftest_scan_structure.py` 用 `ast` 取 `main()` 的 `FunctionDef`，断言
     体内有 `state["lastScanTs"] = now`、末句是 `return 0`、语句数不低于真实值的 90%，
     且体内有 `sessions=` 那条收尾日志；它还会**把当年那一行插回去**（第 0 列的 `def`），
     证明同一套断言会变红——只贴绿色的断言等于没断言。
  2. **端点**：`bin/watchd.sh` 每轮先把 `scan.py` 的输出收进临时文件再原样追加进日志，
     然后若**退出码非 0** 或**这一轮没有 `[scan] sessions=` 收尾行**，就写一行
     `[watchd] scan produced no summary (exit=N)`。于是"每轮只有两行"这件事在日志里自己说得出来。
  3. **判据**：`bin/blind.py` 加一条——`now - state.lastScanTs > 10 × scan_interval_seconds`
     且 `state/watchd.pid` 的进程仍活着时，报**扫描在跑但没有推进（lastScanTs 停在 X，已 N 分钟）**。
     默认 30 秒间隔下五分钟就会开口，而不是等到十八小时后有人来问。
     它的去重签名按 `lastScanTs` 定、**不按措辞定**——话术里带着分钟数，每轮都不一样，
     按措辞去重就永远到不了"说一次"的阈值。


### B16 设计上就该空转的会话，会每半小时买一次唤醒
- **表现**：一个 `every 30m` 的定时任务，提示词第 0 步自带时间窗闸门（"不在窗口内就回一句跳过"）。
  每轮产出一条 `kind=awaiting_user`、`questionLike=false`、`priority=low` 的事件；`low` 不单独唤醒，
  于是它按 `low_wake_minutes` 的节奏搭心跳上车——**一夜六次唤醒，每次都没有任何可做的事**。
- **为什么既有闸够不到**：`active_user_suppressed` 压的是"用户正在连续对话"（窗口内 ≥2 轮 completed run），
  每 30–60 分钟一轮的空转会话永远够不到；而把那个旋钮放宽是**全局**放宽，会把正在干活的会话的真停顿一起藏起来。
- **对策（治本，不是猜文本）**：会话自己在最后一条消息里写标记 `[supervisor:idle]`
  （常量只在 `bin/scan.py` 定义一次：`IDLE_MARKER`）。`scan.py` 命中时给事件加 `detail.idleDeclared=true`，
  `bin/decide.py::self_declared_idle` 只在 **`low` + `questionLike` 恰为 `false` + `idleDeclared` 恰为 `true`**
  三者同时成立时 ack 该事件、不唤醒；其余任何组合照旧唤醒。
- **`fail-open` 是这条规则的立身之本**，四处都往"多唤醒一次"倒：
  1. `questionLike` 缺失（`None`）不算"不是提问"；
  2. 标记必须落在 `looks_like_question` 读的**末尾窗口**内——长报告中间引用一句标记不算数；
  3. 提问判定在**去掉标记之后**的文本上重做（`strip_idle_marker`），所以"…要我改一下吗？[supervisor:idle]"
     仍然是提问。**这一条不是理论风险**：标记是尾部 token，直接带在问句后面会让末行以 `]` 结尾，
     裸问号判据当场失效——第一版就踩过，三条断言里跟"提问"有关的两条一起变红；
  4. 只有 `low` 能被压：`medium`/`high` 的事件带着标记也照样唤醒。
- **静默要能被审计**：被 ack 的事件落进 `inbox/handled.jsonl`，`logs/decide.log` 写一行
  `self-declared-idle: acked N low awaiting_user event(s) (…): 会话自己说没有可做的事`。
  某个会话"该响没响"时，先 grep 这两个地方，再看它最后一条消息里有没有那个标记。
- **关掉它**：`bin/config.json` 的 `idle_declared_suppress: false`（与 `active_user_quiet_minutes: 0` 同一口径：
  没有关法的压制等于没法信任的压制）。
- **断言**：`bin/selftest_decide.py` 的三条合成输入（(a) 有标记 ⇒ 不唤醒；(b) 同一文本去掉标记 ⇒ 唤醒；
  (c) 带标记但是提问 ⇒ 唤醒），加 `bin/selftest_scan.py` 的 `declared_idle` 单测，
  加 `bin/selfcheck.py` 的 `self-declared idle wiring`（标记只有一处拼写、`decide` 的三条件、`inbox.ack`、关法、文档）。
  **只贴绿色不算证据**：把 `declared_idle` 临时改成恒 `False` 重跑，(a) 必须变红。
